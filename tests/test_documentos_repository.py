from datetime import date
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock

import pymysql
import pytest

from modules.documentos import database, service
from modules.documentos.repository import DocumentRepository, _sha256_values, sha256_file


class DocumentRepositoryTest(unittest.TestCase):
    def test_file_hash_is_stable(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = Path(directory) / "report.csv"
            file_path.write_bytes(b"documentos-gce")
            first = sha256_file(file_path)
            second = sha256_file(file_path)

        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_occurrence_hash_changes_when_identity_changes(self):
        first = _sha256_values("CWB1-1", "100", "01", "2026-06-01")
        repeated = _sha256_values("CWB1-1", "100", "01", "2026-06-01")
        changed = _sha256_values("CWB1-1", "100", "93", "2026-06-01")

        self.assertEqual(first, repeated)
        self.assertNotEqual(first, changed)


if __name__ == "__main__":
    unittest.main()


def test_matching_repository_uses_one_query_per_read_and_write_batch():
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [
        {"portal_document_id": 1, "status": "MATCHED", "ssw_document_id": 25},
        {"portal_document_id": 2, "status": "MATCHED", "ssw_document_id": None},
        {"portal_document_id": 3, "status": "NOT_FOUND", "ssw_document_id": None},
    ]
    assert DocumentRepository.find_preserved_matches(connection, [1, 2, 3]) == {1}
    select_sql, select_params = cursor.execute.call_args.args
    assert "IN (%s, %s, %s)" in select_sql and "FOR UPDATE" in select_sql
    assert select_params == (1, 2, 3)

    DocumentRepository.upsert_matches(connection, [(2, 42, "MATCHED", 2, 1), (3, None, "NOT_FOUND", 0, 0)])
    insert_sql, insert_params = cursor.execute.call_args.args
    assert insert_sql.count("%s") == 12
    assert "ON DUPLICATE KEY UPDATE" in insert_sql
    assert insert_params == (2, 42, "MATCHED", 2, 1, "MATCHED", 3, None, "NOT_FOUND", 0, 0, "NOT_FOUND")
    DocumentRepository.upsert_matches(connection, [])
    assert cursor.execute.call_count == 2


@pytest.fixture
def import_matching(monkeypatch, tmp_path):
    importer = service.DocumentImportService(commit_every=2)
    importer.repository = Mock()
    period = date(2026, 12, 3)
    paths = {key: tmp_path / key for key in ("portal_solucionar", "portal_pendencias", "op455", "op930")}
    for path in paths.values():
        path.touch()

    def portal_row(row_id, invoice):
        return SimpleNamespace(row_id=row_id, invoice_number=invoice, invoice_series="1", issue_date=period)

    reports = {
        "SOLUCIONAR": [portal_row(1, "100"), portal_row(2, "200"), portal_row(3, "300")],
        "AGUARDANDO_SOLUCAO": [portal_row(2, "201"), portal_row(4, "400")],
    }
    monkeypatch.setattr(service, "iter_portal", lambda path, kind: iter(reports[kind]))
    monkeypatch.setattr(service, "iter_op455", lambda path: iter(()))
    monkeypatch.setattr(service, "iter_op930", lambda path: iter(()))

    def persist(*, source, records, **kwargs):
        rows = list(records)
        return service.ImportStats(source, 1), rows, {id(row): row.row_id for row in rows}

    monkeypatch.setattr(importer, "_persist_stream", persist)
    repo = importer.repository
    repo.find_preserved_matches.side_effect = lambda conn, keys: {1}.intersection(keys)
    repo.find_document_ids_by_invoice.side_effect = lambda conn, nf, series: {"201": [42], "400": [45, 46]}.get(nf, [])
    repo.find_occurrence_ctrcs_by_invoice.side_effect = lambda conn, nf: ["50"] if nf == "300" else []
    repo.find_document_ids_by_ctrc.return_value = [43]
    repo.counts.return_value = {"document_matches": 4}
    logs = []

    def run():
        return importer.import_month(**paths, period_start=period, period_end=period, progress=logs.append)

    return run, repo, logs


def test_import_matching_preserves_history_and_pending_report_across_batches(import_matching, monkeypatch):
    run, repo, logs = import_matching
    connections = [Mock() for _ in range(3)]
    monkeypatch.setattr(database, "get_connection", Mock(side_effect=connections))
    assert run()["matches"] == {"MATCHED": 2, "AMBIGUOUS": 1, "NOT_FOUND": 0, "PRESERVED": 1}
    assert [call.args[1] for call in repo.find_preserved_matches.call_args_list] == [[1, 2], [3, 4]]
    assert [call.args[1] for call in repo.upsert_matches.call_args_list] == [
        [(2, 42, "MATCHED", 2, 1)],
        [(3, 43, "MATCHED", 1, 1), (4, None, "AMBIGUOUS", 0, 2)],
    ]
    assert all(conn.commit.call_count == 1 and conn.close.call_count == 1 for conn in connections)
    assert any("2/4 documentos" in line for line in logs)
    assert any("Concluído em" in line for line in logs)


def test_import_matching_commit_timeout_stops_before_next_stage(import_matching, monkeypatch):
    run, repo, logs = import_matching
    first, interrupted = Mock(), Mock()
    failure = pymysql.OperationalError(2013, "timed out")
    interrupted.commit.side_effect = failure
    connect = Mock(side_effect=[first, interrupted])
    monkeypatch.setattr(database, "get_connection", connect)
    with pytest.raises(pymysql.OperationalError) as error:
        run()
    assert error.value is failure
    first.rollback.assert_not_called()
    interrupted.rollback.assert_called_once()
    assert connect.call_count == repo.upsert_matches.call_count == 2
    repo.counts.assert_not_called()
    assert any("Falha em commit" in line and "2/4 documentos em lotes confirmados" in line for line in logs)


@pytest.mark.parametrize("commit_timeout", [False, True])
def test_import_data_retries_query_but_never_repeats_uncertain_commit(monkeypatch, commit_timeout):
    importer = service.DocumentImportService(database_retries=2)
    first, second = Mock(), Mock()
    failure = pymysql.OperationalError(2013, "timed out")
    connect = Mock(side_effect=[first, second])
    monkeypatch.setattr(service, "get_connection", connect)
    monkeypatch.setattr(service.time, "sleep", Mock())
    if commit_timeout:
        first.commit.side_effect = failure
        save = Mock(return_value=(1, True))
    else:
        save = Mock(side_effect=[failure, (1, True)])
    row = object()
    kwargs = dict(source="OP455", records=[row], import_id=1, progress=None, save=save)
    if commit_timeout:
        with pytest.raises(pymysql.OperationalError) as error:
            importer._save_batch(**kwargs)
        assert error.value is failure
        assert connect.call_count == save.call_count == 1
        second.commit.assert_not_called()
    else:
        assert importer._save_batch(**kwargs) == (1, 0, {id(row): 1})
        assert connect.call_count == save.call_count == 2
        second.commit.assert_called_once()
    first.rollback.assert_called_once()
    first.close.assert_called_once()
