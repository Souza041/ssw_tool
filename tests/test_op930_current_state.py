from datetime import date
from types import SimpleNamespace

import pandas as pd

from modules.incidentes.schemas import DashboardFilters
from modules.incidentes.service import IncidentesService
from operations.incidentes.op101_history import OP101History


def _history_row(when, code, *, included=None):
    return (f"<r><f0>{included or when}</f0><f3>{when}</f3>"
            f"<f5>{code}</f5><f6>Complemento preservado</f6></r>")


def test_op101_selects_latest_effective_occurrence_before_display_limit():
    history = OP101History(SimpleNamespace())
    history.consultar_sequencial = lambda **_: "1"
    history.abrir_ctrc = lambda **_: ""
    latest = [
        _history_row("16/12/26 01:40", "Instrução para NF 123"),
        *[_history_row("16/12/26 01:39", "Aguardando documento") for _ in range(5)],
        _history_row("16/12/26 01:38", "46 - Entregue"),
        _history_row("02/12/26 13:15", "57 - Atraso"),
    ]
    history.abrir_ocorrencias = lambda **_: "".join(latest)
    result = history.consultar_historico("AAA123456", limite=5)
    assert len(result["ocorrencias"]) == 8
    assert result["ultimo_registro"]["codigo"] == ""
    assert result["ultimo_registro"]["complemento"] == "Complemento preservado"
    assert result["ultima_ocorrencia"]["codigo"] == "46"


def test_op101_orders_out_of_order_rows_and_equal_local_times_deterministically():
    parser = OP101History(SimpleNamespace())
    html = "".join([
        _history_row("02/12/26 13:15", "57 - Atraso"),
        _history_row("16/12/26 01:38", "46 - Entregue", included="16/12/26 01:38"),
        _history_row("16/12/26 01:38", "52 - Atual", included="16/12/26 01:39"),
        _history_row("14/12/26 12:00", "Instrução 123 sem código"),
    ])
    ordered = parser.extrair_historico(html)
    assert [item["codigo"] for item in ordered] == ["52", "46", "", "57"]


def _row(ctrc, reported, current, *, value="100,00", status="OK", unit="CWB",
         client="C1", product="P1", issued="10/12/2026"):
    return {
        "CTRC": ctrc, "COD_OCOR": reported, "_OC_NORMALIZADA": reported,
        "OC_ULTIMA_OP101": current, "STATUS_OP101": status,
        "VALOR_CARGA_CTE": value, "COBERTURA_XML": "PROCESSADO",
        "UNID_OCOR": unit, "NOME_PAGADOR": client, "GRUPO_CLIENTE": "G1",
        "DESCRICAO_PRODUTO_PREDOMINANTE": product,
        "STATUS_VALIDACAO_DEBITO": "DEBITO", "EMISSAO_CTRC": issued,
        "DATA_OCORRENCIA": "16/12/2026", "NRO_NOTA_FISCAL": "NF-1",
    }


class _Repository:
    def __init__(self, audit, volume):
        self.audit = pd.DataFrame(audit)
        self.volume = pd.DataFrame(volume)

    def snapshot_atual(self):
        return SimpleNamespace(nome="fixture.xlsx", atualizado_em=0)

    def auditoria(self):
        return self.audit.copy()

    def carregar_volume(self):
        return self.volume.copy()


def test_dashboard_uses_one_current_incident_per_ctrc_with_valid_denominators():
    audit = [
        _row("A", "57", "46"),
        _row("B", "57", "01"),
        _row("C", "57", "52", value="100,00"),
        *[_row("D", "57", "57", value="200,00") for _ in range(3)],
        _row("E", "57", "", status="ERRO"),
    ]
    volume = [_row(key, "57", "", value="") for key in "ABCDEF"]
    service = IncidentesService(_Repository(audit, volume))
    all_data = service.dashboard()
    assert all_data.meta.total_before_filters == 2
    assert (all_data.kpis.total_ctrcs, all_data.kpis.total_registros) == (2, 2)
    assert all_data.kpis.total_ctrcs_volume_op930 == 6
    assert all_data.kpis.indice_incidencia_op930 == 33.33
    assert all_data.kpis.valor_total_carga == 300.0
    assert {option.value for option in all_data.filter_options.codigos_ocorrencia} == {"52", "57"}

    oc57 = service.dashboard(DashboardFilters(codigos_ocorrencia=["57"]))
    assert (oc57.kpis.total_ctrcs, oc57.kpis.total_registros) == (1, 1)
    assert oc57.kpis.indice_incidencia_op930 == 16.67
    assert oc57.kpis.valor_total_carga == 200.0
    assert service.dashboard(DashboardFilters(codigos_ocorrencia=["52"])).kpis.total_ctrcs == 1
    assert service.dashboard(DashboardFilters(status_debito=["DEBITO"])).kpis.indice_incidencia_op930 == 33.33
    assert service.dashboard(DashboardFilters(data_inicial=date(2026, 12, 10),
                                              data_final=date(2026, 12, 10))).kpis.indice_incidencia_op930 == 33.33
    combined = service.dashboard(DashboardFilters(
        codigos_ocorrencia=["57"], unidades=["CWB"], clientes=["C1"], produtos=["P1"]
    ))
    assert combined.kpis.indice_incidencia_op930 == 16.67

    no_product = pd.DataFrame(volume).drop(columns=["DESCRICAO_PRODUTO_PREDOMINANTE"])
    missing = IncidentesService(_Repository(audit, no_product)).dashboard(DashboardFilters(produtos=["P1"]))
    assert missing.kpis.total_ctrcs_volume_op930 is None
    assert missing.kpis.indice_incidencia_op930 is None
    scoped_volume = [dict(item) for item in volume]
    scoped_volume[-1].update(NOME_PAGADOR="C2", UNID_OCOR="GRU",
                             DESCRICAO_PRODUTO_PREDOMINANTE="P2", EMISSAO_CTRC="11/12/2026")
    scoped = IncidentesService(_Repository(audit, scoped_volume))
    for selected in (
        DashboardFilters(clientes=["C1"]), DashboardFilters(unidades=["CWB"]),
        DashboardFilters(produtos=["P1"]),
        DashboardFilters(data_inicial=date(2026, 12, 10), data_final=date(2026, 12, 10)),
    ):
        result = scoped.dashboard(selected).kpis
        assert result.total_ctrcs_volume_op930 == 5
        assert result.indice_incidencia_op930 == 40.0
    inconsistent = [dict(item) for item in audit]
    inconsistent[5]["VALOR_CARGA_CTE"] = "300,00"
    financial = IncidentesService(_Repository(inconsistent, volume)).dashboard().kpis
    assert financial.valor_total_carga == 100.0
    assert financial.valor_total_carga_parcial


def test_2000_rows_flow_from_op930_to_current_dashboard_without_losing_audit(tmp_path, monkeypatch):
    from operations.incidentes import workflow

    audit = pd.DataFrame([
        _row(f"AAA{i:06d}", "57", "", value="100,00")
        for i in range(500) for _ in range(4)
    ])
    calls = []

    def consult(*, serie_numero_ctrc, limite):
        calls.append(serie_numero_ctrc)
        number = int(serie_numero_ctrc[-6:])
        code = ("57", "46", "52", "")[number % 4]
        last = {"codigo": code, "descricao": "Atual", "data_hora": "16/12/26 01:38"} if code else None
        return {"ctrc": serie_numero_ctrc, "sequencial": str(number + 1),
                "tipo_operacao": "COLETA", "ocorrencias": [last] if last else [],
                "ultimo_registro": last, "ultima_ocorrencia": last}

    monkeypatch.setattr(workflow, "OP930Report", lambda _: SimpleNamespace(
        gerar_e_baixar_por_cnpj=lambda **_: tmp_path / "simulado.xlsx"))
    monkeypatch.setattr(workflow, "extrair_volume_op930", lambda **_: audit.copy())
    monkeypatch.setattr(workflow, "tratar_op930", lambda **_: audit.copy())
    monkeypatch.setattr(workflow, "OP101History", lambda *_a, **_kw: SimpleNamespace(consultar_historico=consult))

    def download(**kwargs):
        result = kwargs["df"].copy()
        result["STATUS_DOWNLOAD_XML"] = ["ERRO"] * 16 + ["OK"] * (len(result) - 16)
        result["STATUS_PARSER_XML"] = ["IGNORADO_DOWNLOAD"] * 16 + ["OK"] * (len(result) - 16)
        result.loc[result.index[:16], "VALOR_CARGA_CTE"] = None
        result.attrs["xml_download_interrompido"] = False
        return result

    monkeypatch.setattr(workflow, "baixar_xmls_cte", download)
    monkeypatch.setattr(workflow, "enriquecer_base_com_xml_cte", lambda **kwargs: kwargs["df"])
    published = []
    workflow.executar_incidentes_op930(
        object(), "011226", "161226", tmp_path / "out", grupos={"G1": ["1"]},
        publicar=lambda audit_path, volume_path: published.append((audit_path, volume_path)),
    )
    assert len(calls) == len(set(calls)) == 500
    assert len(published) == 1
    audit_path, volume_path = published[0]
    result = pd.read_excel(audit_path, sheet_name="AUDITORIA")
    assert len(result) == 2000
    assert result["CTRC"].nunique() == 500
    assert result["OC_ULTIMA_OP101"].notna().sum() >= 1000
    service = IncidentesService(_Repository(result, pd.read_excel(volume_path)))
    dashboard = service.dashboard()
    assert (dashboard.kpis.total_ctrcs, dashboard.kpis.total_ctrcs_volume_op930) == (250, 500)
    assert dashboard.kpis.indice_incidencia_op930 == 50.0
    assert dashboard.kpis.valor_total_carga == 24800.0
    assert dashboard.kpis.valor_total_carga_parcial
    assert service.dashboard(DashboardFilters(codigos_ocorrencia=["57"])).kpis.total_ctrcs == 125
