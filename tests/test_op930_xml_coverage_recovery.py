from types import SimpleNamespace

import pandas as pd
import pytest

from operations.incidentes import recovery, workflow
from operations.incidentes import xml_enricher
from operations.incidentes.analytics import preparar_base_analitica, soma_valor_conhecido
from operations.incidentes.danfe_downloader import XMLCTeDownloader, XMLIndisponivelSSW
from operations.incidentes.xml_coverage import (
    UNAVAILABLE, UNKNOWN, classify_xml, download_pendencies_are_publishable, with_xml_coverage,
)
from web.jobs import Job, _finish_manual_result


def _rows(pending_status):
    total = 1801
    return pd.DataFrame({
        "CTRC": [f"CTRC{i:06}" for i in range(total)],
        "SEQUENCIAL_CTRC": [str(i + 1) for i in range(total)],
        "STATUS_OP101": ["OK"] * total,
        "STATUS_DOWNLOAD_XML": ["OK"] * 1785 + [pending_status] * 16,
        "STATUS_PARSER_XML": ["OK"] * 1785 + ["IGNORADO_DOWNLOAD"] * 16,
        "VALOR_CARGA_CTE": [100] * 1785 + [None] * 16,
    })


@pytest.mark.parametrize("status,category,interrupted", [
    ("INDISPONIVEL_SSW", UNAVAILABLE, False),
    ("ERRO", UNKNOWN, False),
    ("ERRO", UNKNOWN, True),
])
def test_1801_xmls_classify_and_control_publication(tmp_path, monkeypatch, status, category, interrupted):
    frame = _rows(status)
    monkeypatch.setattr(workflow, "OP930Report", lambda _: SimpleNamespace(
        gerar_e_baixar_por_cnpj=lambda **_: tmp_path / "fake.xlsx"))
    monkeypatch.setattr(workflow, "extrair_volume_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "tratar_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "enriquecer_base_com_op101", lambda **kw: kw["df"])
    monkeypatch.setattr(workflow, "preparar_base_analitica", lambda df: df)
    def downloaded(**kwargs):
        result = kwargs["df"].copy()
        result.attrs["xml_download_interrompido"] = interrupted
        return result
    monkeypatch.setattr(workflow, "baixar_xmls_cte", downloaded)
    monkeypatch.setattr(workflow, "enriquecer_base_com_xml_cte", lambda **kw: kw["df"])
    monkeypatch.setattr(workflow, "exportar_incidentes", lambda **kw: kw["df"].to_excel(kw["caminho_saida"], index=False))
    published = []
    monkeypatch.setattr(workflow, "publicar_incidentes", lambda **kw: published.append(kw))
    job = Job("coverage")
    result = workflow.executar_incidentes_op930(
        object(), "011226", "071226", tmp_path / "output", grupos={"G": ["1"]}, job=job,
    )
    assert len(pd.read_excel(result)) == 1801
    assert job.op930_xml_coverage["PROCESSADO"] == 1785
    assert job.op930_xml_coverage[category] == 16
    assert bool(published) is not interrupted
    assert bool(getattr(job, "op930_partial", False)) is interrupted
    assert getattr(job, "op930_pending", 0) == (16 if status == "ERRO" and not interrupted else 0)


def test_recovery_only_retries_pending_rows_without_repeating_op101(tmp_path, monkeypatch):
    source = tmp_path / "original.xlsx"
    rows = _rows("ERRO")
    rows["ARQUIVO_ZIP_CTE"] = ["Z:/temporario/removido.zip"] * 1785 + [""] * 16
    for offset in range(4):
        rows.loc[1797 + offset, ["CTRC", "SEQUENCIAL_CTRC"]] = rows.loc[
            1785 + offset, ["CTRC", "SEQUENCIAL_CTRC"]
        ].values
    rows.to_excel(source, sheet_name="AUDITORIA", index=False)
    visited = []

    def download(**kwargs):
        subset = kwargs["df"].copy()
        visited.extend(subset["CTRC"])
        subset["STATUS_DOWNLOAD_XML"] = "OK"
        return subset

    monkeypatch.setattr(recovery, "baixar_xmls_cte", download)
    monkeypatch.setattr(recovery, "enriquecer_base_com_xml_cte",
                        lambda **kw: kw["df"].assign(STATUS_PARSER_XML="OK", VALOR_CARGA_CTE=200))
    monkeypatch.setattr(recovery, "exportar_incidentes",
                        lambda **kw: kw["df"].to_excel(kw["caminho_saida"], sheet_name="AUDITORIA", index=False))
    target, counts = recovery.recuperar_xmls_pendentes(
        source, client=object(), output_dir=tmp_path / "recovered", expected_rows=1801,
        extraction_verified=True, checkpoint=None,
    )
    assert len(visited) == 16 and len(set(visited)) == 12 and counts == {"PROCESSADO": 1801}
    assert pd.read_excel(source)["VALOR_CARGA_CTE"].iloc[0] == 100
    assert pd.read_excel(target)["VALOR_CARGA_CTE"].iloc[-1] == 200
    with pytest.raises(ValueError, match="Integridade"):
        recovery.recuperar_xmls_pendentes(source, client=object(), output_dir=tmp_path / "no",
                                          expected_rows=1801, extraction_verified=False)


def test_unknown_and_missing_sequence_are_not_legitimate_absence():
    frame, counts = with_xml_coverage(pd.DataFrame({
        "STATUS_DOWNLOAD_XML": ["SEM_SEQUENCIAL", "", "INDISPONIVEL_SSW"],
        "STATUS_PARSER_XML": ["IGNORADO_DOWNLOAD"] * 3,
    }))
    assert counts == {"CAUSA_DESCONHECIDA": 2, "INDISPONIVEL_COMPROVADO": 1}


def test_missing_xml_financial_value_is_unknown_not_zero():
    rows, _ = with_xml_coverage(_rows("INDISPONIVEL_SSW"))
    analytic = preparar_base_analitica(rows)
    assert pd.isna(analytic["AN_VALOR_CARGA"].iloc[-1])
    assert pd.isna(soma_valor_conhecido(analytic["AN_VALOR_CARGA"]))


def test_only_explicit_no_content_response_proves_unavailability():
    response = SimpleNamespace(status_code=204, headers={}, content=b"")
    with pytest.raises(XMLIndisponivelSSW):
        XMLCTeDownloader.validar_resposta(response, "42")
    response.status_code = 200
    with pytest.raises(ValueError, match="arquivo vazio"):
        XMLCTeDownloader.validar_resposta(response, "42")
    # O diagnóstico do job de 16/12 aponta para este ValueError: HTTP 200 com HTML.
    response.content = b"<html><body>Resposta do SSW</body></html>"
    response.headers = {"content-type": "text/html; charset=iso-8859-1"}
    with pytest.raises(ValueError, match="página HTML em vez do ZIP"):
        XMLCTeDownloader.validar_resposta(response, "42")


def test_coverage_distinguishes_transport_parser_and_not_applicable():
    assert classify_xml("ERRO", "IGNORADO_DOWNLOAD", "Falha no download XML (timeout).") == "FALHA_TEMPORARIA"
    assert classify_xml("OK", "ERRO") == "FALHA_PROCESSAMENTO"
    assert classify_xml("IGNORADO_NAO_DEBITO", "IGNORADO_DOWNLOAD") == "NAO_APLICAVEL"
    assert classify_xml("ERRO", "IGNORADO_DOWNLOAD", "Falha no download XML (internal).") == UNKNOWN


def test_structural_xml_failures_remain_blocked():
    rows, _ = with_xml_coverage(_rows("ERRO"))
    assert download_pendencies_are_publishable(rows, finished=True)
    assert not download_pendencies_are_publishable(rows, finished=False)
    rows.loc[1785, "STATUS_DOWNLOAD_XML"] = "SEM_SEQUENCIAL"
    rows, _ = with_xml_coverage(rows)
    assert not download_pendencies_are_publishable(rows, finished=True)
    all_failed, _ = with_xml_coverage(_rows("ERRO").assign(
        STATUS_DOWNLOAD_XML="ERRO", STATUS_PARSER_XML="IGNORADO_DOWNLOAD",
    ))
    assert not download_pendencies_are_publishable(all_failed, finished=True)
    all_unavailable, _ = with_xml_coverage(_rows("INDISPONIVEL_SSW").assign(
        STATUS_DOWNLOAD_XML="INDISPONIVEL_SSW", STATUS_PARSER_XML="IGNORADO_DOWNLOAD",
    ))
    assert download_pendencies_are_publishable(all_unavailable, finished=True)
    rows.loc[1785, "STATUS_DOWNLOAD_XML"] = "OK"
    rows.loc[1785, "STATUS_PARSER_XML"] = "ERRO"
    rows, _ = with_xml_coverage(rows)
    assert not download_pendencies_are_publishable(rows, finished=True)


def test_backend_reports_published_with_pending_without_requiring_recovery(tmp_path, monkeypatch):
    from operations.incidentes import workflow as incident_workflow
    (tmp_path / "0").write_bytes(b"audit")
    (tmp_path / "1").write_bytes(b"volume")
    published = []
    monkeypatch.setattr(incident_workflow, "publicar_incidentes", lambda **kw: published.append(kw))
    job = Job("pending-result")
    files = [{"name": "audit.xlsx"}, {"name": "volume.xlsx"}]
    result = _finish_manual_result(job, "ssw.manual.incidentes_op930", {
        "op930_partial": False, "op930_pending": 16,
        "op930_xml_coverage": {"PROCESSADO": 1785, "CAUSA_DESCONHECIDA": 16},
    }, tmp_path, files)
    assert result == files[:1] and published
    assert job.outcome == "complete_with_pending" and job.publication_status == "published"


def test_prepare_existing_artifacts_without_ssw_or_temporary_xmls(tmp_path, monkeypatch):
    original, audit, volume = (tmp_path / name for name in ("base.xlsx", "audit.xlsx", "volume.xlsx"))
    rows = _rows("ERRO")
    rows[["CTRC"]].to_excel(original, index=False)
    rows.to_excel(audit, sheet_name="AUDITORIA", index=False)
    pd.DataFrame({"CTRC": ["CTRC000000", "CTRC000001"]}).to_excel(volume, index=False)
    monkeypatch.setattr(recovery, "exportar_incidentes",
                        lambda **kw: kw["df"].to_excel(kw["caminho_saida"], sheet_name="AUDITORIA", index=False))
    prepared, same_volume, counts = recovery.preparar_publicacao_existente(
        audit, original, volume, output_dir=tmp_path / "prepared", expected_rows=1801,
        extraction_verified=True, download_finished_verified=True,
    )
    assert same_volume == volume and counts == {"PROCESSADO": 1785, UNKNOWN: 16}
    assert len(pd.read_excel(prepared, sheet_name="AUDITORIA")) == 1801
    assert pd.isna(pd.read_excel(prepared, sheet_name="AUDITORIA")["VALOR_CARGA_CTE"].iloc[-1])
    without_temporary_base, _, _ = recovery.preparar_publicacao_existente(
        audit, None, volume, output_dir=tmp_path / "without-old-temp", expected_rows=1801,
        extraction_verified=True, download_finished_verified=True,
    )
    assert len(pd.read_excel(without_temporary_base)) == 1801
    altered = rows.copy()
    altered.loc[0, "CTRC"] = "CTRC-ALTERADO"
    altered_path = tmp_path / "altered.xlsx"
    altered.to_excel(altered_path, sheet_name="AUDITORIA", index=False)
    with pytest.raises(ValueError, match="linhas de origem alteradas"):
        recovery.preparar_publicacao_existente(
            altered_path, original, volume, output_dir=tmp_path / "tampered", expected_rows=1801,
            extraction_verified=True, download_finished_verified=True,
        )
    with pytest.raises(ValueError, match="Manifesto"):
        recovery.preparar_publicacao_existente(
            audit, original, volume, output_dir=tmp_path / "unsafe", expected_rows=1801,
            extraction_verified=False, download_finished_verified=True,
        )


def test_xml_failure_signature_is_preserved_for_repeated_sequential(tmp_path, monkeypatch):
    class Downloader:
        def __init__(self, client, output_dir):
            pass

        def baixar(self, *, sequencial, ctrc):
            raise ValueError("resposta privada do SSW")

    monkeypatch.setattr(xml_enricher, "XMLCTeDownloader", Downloader)
    rows = pd.DataFrame({"CTRC": ["CWN159562-8", "CWN159562-8"],
                         "SEQUENCIAL_CTRC": ["10048112", "10048112"]})
    result = xml_enricher.baixar_xmls_cte(rows, object(), tmp_path)
    assert result["STATUS_DOWNLOAD_XML"].tolist() == ["ERRO", "ERRO_CACHE"]
    assert result["TIPO_ERRO_DOWNLOAD_XML"].tolist() == ["ValueError", "ValueError"]
    assert result["ORIGEM_ERRO_DOWNLOAD_XML"].str.match(r"test_op930_xml_coverage_recovery.py:\d+").all()
    assert "resposta privada" not in str(result.to_dict())
