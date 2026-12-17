from collections import Counter
from datetime import datetime
import json
import os
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pandas as pd
import pytest
import requests

from modules.local_agent import windows_app
from operations.incidentes import enrich, xml_enricher
from operations.incidentes.checkpoint import OP101Checkpoint, XMLCheckpoint
from operations.incidentes.op101_history import OP101History


def record(ctrc):
    return {"ctrc": ctrc, "ocorrencias": [], "ultima_ocorrencia": None, "sequencial": "1"}


def test_checkpoint_round_trips_parser_datetimes_without_default_str(tmp_path):
    checkpoint = OP101Checkpoint(tmp_path, ("agent", "rod", "alice", "CWB", "start", "end"))
    parsed = datetime(2026, 12, 14, 10, 20, 30)
    occurrence = OP101History.mapear_ocorrencia(
        object.__new__(OP101History),
        {"f0": "14/12/26 10:20:30", "f3": "14/12/26 10:20:30", "f5": "99 - TESTE"},
    )
    assert occurrence["inclusao_dt"] == parsed
    result = {**record("VIP523730-1"), "ocorrencias": [occurrence],
              "ultimo_registro": occurrence, "ultima_ocorrencia": occurrence}

    # Implementação anterior de checkpoint.save(): json.dumps(record).
    with pytest.raises(TypeError) as failure:
        json.dumps(result, ensure_ascii=False)
    assert "datetime" in str(failure.value)

    checkpoint.save("VIP523730-1", result)
    restored = checkpoint.load("VIP523730-1")

    assert restored["ocorrencias"][0]["inclusao_dt"] == parsed
    assert restored["ocorrencias"][0]["data_hora_dt"] == parsed
    assert isinstance(restored["ocorrencias"][0]["data_hora_dt"], datetime)
    with pytest.raises(TypeError):
        checkpoint.save("VIP523730-1", {**result, "unexpected": object()})


def test_0217_checkpoint_format_remains_readable_without_touching_original(tmp_path):
    from operations.incidentes.checkpoint import _checkpoint_value
    from modules.local_agent.windows_credentials import protect_token

    scope = ("agent", "rod", "alice", "CWB", "start", "end")
    checkpoint = OP101Checkpoint(tmp_path, scope)
    parsed = datetime(2026, 12, 17, 8, 16, 44)
    legacy = {**record("POA241097-4"), "ocorrencias": [{"inclusao_dt": parsed}]}
    encoded = json.dumps(_checkpoint_value(legacy), ensure_ascii=False)
    if os.name == "nt":
        encoded = protect_token(encoded)
    path = checkpoint._path("POA241097-4")
    path.write_text(encoded, encoding="utf-8")
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    restored = OP101Checkpoint(tmp_path, scope).load("POA241097-4")
    assert restored["ocorrencias"][0]["inclusao_dt"] == parsed
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_checkpoint_serialization_failure_does_not_interrupt_op101(tmp_path, monkeypatch):
    checkpoint = OP101Checkpoint(tmp_path, ("scope",))
    monkeypatch.setattr(checkpoint, "save", lambda *_: (_ for _ in ()).throw(TypeError("unsupported")))
    result = enrich.enriquecer_base_com_op101(
        pd.DataFrame({"CTRC": ["VIP523730-1"]}),
        SimpleNamespace(consultar_historico=lambda **_: record("VIP523730-1")),
        checkpoint=checkpoint,
    )
    assert result["STATUS_OP101"].tolist() == ["OK"]
    assert not result.attrs["op101_interrompida"]


def test_1540_rows_resume_with_duplicate_ctrcs_and_second_read_pass(tmp_path):
    ids = ["AAA123456", "BBB123456", "CCC123456", "DDD123456"]
    frame = pd.DataFrame({"CTRC": ids * 385})
    scope = ("agent", "rod", "alice", "CWB", "start", "end")
    OP101Checkpoint(tmp_path, scope).save(ids[0], record(ids[0]))
    calls = Counter()
    progress = []

    def read(*, serie_numero_ctrc, limite):
        calls[serie_numero_ctrc] += 1
        if serie_numero_ctrc == ids[1] and calls[ids[1]] == 1:
            raise requests.Timeout("private timeout")
        if serie_numero_ctrc == ids[2]:
            raise ValueError("private parser detail")
        return record(serie_numero_ctrc)

    result = enrich.enriquecer_base_com_op101(
        frame, SimpleNamespace(consultar_historico=read), checkpoint=OP101Checkpoint(tmp_path, scope),
        progress=lambda done, total: progress.append(done),
    )
    assert len(result) == 1540
    assert result["STATUS_OP101"].value_counts().to_dict() == {"OK": 1155, "ERRO": 385}
    assert calls == {ids[1]: 2, ids[2]: 1, ids[3]: 1}
    assert result.attrs["op101_metricas"] == {
        "registros": 1540, "ctrcs_unicos": 4, "consultas": 4,
        "cache_hits": 1920, "checkpoint_hits": 1, "retries": 1,
    }
    assert progress[-1] == 1540 and progress == sorted(progress)
    assert not result.attrs["op101_interrompida"]


def test_debit_error_halts_with_persistent_sanitized_trace(tmp_path, monkeypatch):
    job_id = str(uuid4())
    monkeypatch.setattr(windows_app, "default_config_path", lambda: tmp_path / "config.json")
    import logging
    names = [windows_app.__name__, "modules.local_agent.remote_auth",
             "modules.local_agent.ssw_tasks.gce", "modules.local_agent.executor"]
    loggers = [logging.getLogger(name) for name in names]
    for logger in loggers:
        monkeypatch.setattr(logger, "handlers", list(logger.handlers))
        monkeypatch.setattr(logger, "propagate", logger.propagate)
        monkeypatch.setattr(logger, "level", logger.level)

    def validate(*args, **kwargs):
        raise TypeError("sensitive-credential")
    monkeypatch.setattr(enrich, "validar_debito", validate)
    log_path = windows_app._configure_logging()
    try:
        rows = enrich.enriquecer_base_com_op101(
            pd.DataFrame({"CTRC": ["AAA123456", "BBB123456"]}),
            SimpleNamespace(consultar_historico=lambda **kw: record(kw["serie_numero_ctrc"])),
            job=SimpleNamespace(agent_job_id=job_id, logs=SimpleNamespace(put=lambda *_: None)),
        )
        assert rows["STATUS_OP101"].tolist() == ["ERRO", "PENDENTE"]
        log = log_path.read_text(encoding="utf-8")
        assert "op101_debito" in log and job_id in log and "TypeError" in log
        assert "test_op930_resume_resilience.py:" in log
        assert "sensitive-credential" not in log
    finally:
        loggers[0].handlers[-1].close()


def test_xml_checkpoint_resumes_only_verified_current_scope(tmp_path, monkeypatch):
    calls = []
    def constructor(client, output_dir):
        output_dir.mkdir(exist_ok=True)
        def download(*, sequencial, ctrc):
            calls.append(sequencial)
            if sequencial == "2" and calls.count("2") == 1:
                raise requests.ConnectionError("private response")
            path = output_dir / f"{sequencial}.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("cte.xml", "<cte/>")
            return path
        return SimpleNamespace(baixar=download)

    monkeypatch.setattr(xml_enricher, "XMLCTeDownloader", constructor)
    scope = ("agent", "rod", "alice", "CWB", "start", "end")
    frame = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456"], "SEQUENCIAL_CTRC": ["1", "2"]})
    checkpoint = XMLCheckpoint(tmp_path, scope)
    first = xml_enricher.baixar_xmls_cte(frame, None, tmp_path / "first", checkpoint=checkpoint)
    assert first["STATUS_DOWNLOAD_XML"].tolist() == ["OK", "ERRO"]
    resumed = XMLCheckpoint(tmp_path, scope)
    second = xml_enricher.baixar_xmls_cte(frame, None, tmp_path / "second", checkpoint=resumed)
    assert calls == ["1", "2", "2"]
    assert second["STATUS_DOWNLOAD_XML"].tolist() == ["OK", "OK"]
    assert XMLCheckpoint(tmp_path, (*scope, "other")).restore("AAA123456", "1", tmp_path) is None
    assert resumed.restore("AAA123456", "999", tmp_path) is None
    entry = resumed._path(resumed._identity("AAA123456", "1"))
    os.utime(entry, (1, 1))
    assert resumed.restore("AAA123456", "1", tmp_path) is None
    entry = resumed._path(resumed._identity("BBB123456", "2"))
    entry.write_text("corrupt", encoding="ascii")
    assert resumed.restore("BBB123456", "2", tmp_path) is None


def test_xml_cache_uses_document_and_sequence_identity(tmp_path, monkeypatch):
    calls = []

    def constructor(client, output_dir):
        def download(*, sequencial, ctrc):
            calls.append((ctrc, sequencial))
            return tmp_path / f"{ctrc}-{sequencial}.zip"
        return SimpleNamespace(baixar=download)

    monkeypatch.setattr(xml_enricher, "XMLCTeDownloader", constructor)
    rows = pd.DataFrame({"CTRC": ["A", "A", "B", "B"],
                         "SEQUENCIAL_CTRC": ["1", "1", "1", "1"]})
    result = xml_enricher.baixar_xmls_cte(rows, None, tmp_path)
    assert calls == [("A", "1"), ("B", "1")]
    assert result["STATUS_DOWNLOAD_XML"].tolist() == ["OK", "CACHE", "OK", "CACHE"]
    assert result.attrs["xml_metricas"] == {"registros": 4, "downloads": 2,
                                             "cache_hits": 2, "checkpoint_hits": 0,
                                             "tentativas_http": None}


def test_isolated_xml_download_failure_keeps_rows_and_publishes_with_pending(tmp_path, monkeypatch):
    from operations.incidentes import workflow
    from web.jobs import Job

    frame = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456"]})
    monkeypatch.setattr(workflow, "OP930Report", lambda _: SimpleNamespace(
        gerar_e_baixar_por_cnpj=lambda **_: tmp_path / "fake.xlsx"))
    monkeypatch.setattr(workflow, "extrair_volume_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "tratar_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "enriquecer_base_com_op101",
                        lambda **kw: kw["df"].assign(STATUS_OP101="OK"))
    monkeypatch.setattr(workflow, "preparar_base_analitica", lambda df: df)
    monkeypatch.setattr(workflow, "baixar_xmls_cte",
                        lambda **kw: kw["df"].assign(STATUS_DOWNLOAD_XML=["OK", "ERRO"]))
    monkeypatch.setattr(workflow, "enriquecer_base_com_xml_cte",
                        lambda **kw: kw["df"].assign(STATUS_PARSER_XML=["OK", "IGNORADO_DOWNLOAD"]))
    published = []
    monkeypatch.setattr(workflow, "publicar_incidentes", lambda **kw: published.append(kw))
    job = Job("job")
    audit = workflow.executar_incidentes_op930(
        object(), "01/12/2026", "02/12/2026", tmp_path / "work", grupos={"G": ["111"]}, job=job,
    )
    assert not getattr(job, "op930_partial", False) and job.op930_pending == 1
    assert "Concluído com pendências" in job.error
    assert "auditoria" in audit.name and published
    assert len(pd.read_excel(audit, sheet_name="AUDITORIA")) == 2
