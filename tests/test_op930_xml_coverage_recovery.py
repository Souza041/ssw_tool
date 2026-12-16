from types import SimpleNamespace

import pandas as pd
import pytest

from operations.incidentes import recovery, workflow
from operations.incidentes.analytics import preparar_base_analitica, soma_valor_conhecido
from operations.incidentes.danfe_downloader import XMLCTeDownloader, XMLIndisponivelSSW
from operations.incidentes.xml_coverage import UNAVAILABLE, UNKNOWN, classify_xml, with_xml_coverage
from web.jobs import Job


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


@pytest.mark.parametrize("status,partial", [("INDISPONIVEL_SSW", False), ("ERRO", True)])
def test_1801_xmls_classify_and_control_publication(tmp_path, monkeypatch, status, partial):
    frame = _rows(status)
    monkeypatch.setattr(workflow, "OP930Report", lambda _: SimpleNamespace(
        gerar_e_baixar_por_cnpj=lambda **_: tmp_path / "fake.xlsx"))
    monkeypatch.setattr(workflow, "extrair_volume_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "tratar_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "enriquecer_base_com_op101", lambda **kw: kw["df"])
    monkeypatch.setattr(workflow, "preparar_base_analitica", lambda df: df)
    monkeypatch.setattr(workflow, "baixar_xmls_cte", lambda **kw: kw["df"])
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
    assert job.op930_xml_coverage[UNAVAILABLE if not partial else UNKNOWN] == 16
    assert bool(published) is not partial
    assert bool(getattr(job, "op930_partial", False)) is partial


def test_recovery_only_retries_pending_rows_without_repeating_op101(tmp_path, monkeypatch):
    source = tmp_path / "original.xlsx"
    rows = _rows("ERRO")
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
        extraction_verified=True,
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


def test_coverage_distinguishes_transport_parser_and_not_applicable():
    assert classify_xml("ERRO", "IGNORADO_DOWNLOAD", "Falha no download XML (timeout).") == "FALHA_TEMPORARIA"
    assert classify_xml("OK", "ERRO") == "FALHA_PROCESSAMENTO"
    assert classify_xml("IGNORADO_NAO_DEBITO", "IGNORADO_DOWNLOAD") == "NAO_APLICAVEL"
    assert classify_xml("ERRO", "IGNORADO_DOWNLOAD", "Falha no download XML (internal).") == UNKNOWN
