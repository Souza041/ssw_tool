from datetime import date
from html import unescape
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pandas as pd

from modules.incidentes.repository import IncidentesRepository
from modules.incidentes.schemas import DashboardFilters
from modules.incidentes.service import IncidentesService


def row(ctrc, *, grupo="G1", cliente="C1", emissao="10/12/2026", ocorrencia="11/12/2026",
        codigo="11", status="DEBITO", regra="CODIGO_DEBITO_CONFIRMADO", valor="100,00"):
    return {
        "CTRC": ctrc, "GRUPO_CLIENTE": grupo, "NOME_PAGADOR": cliente,
        "EMISSAO_CTRC": emissao, "DATA_OCORRENCIA": ocorrencia,
        "COD_OCOR": codigo, "STATUS_VALIDACAO_DEBITO": status,
        "REGRA_VALIDACAO_DEBITO": regra, "VALOR_CARGA_CTE": valor,
        "NRO_NOTA_FISCAL": "NF-1", "UNID_OCOR": "CWB",
    }


class Repository:
    def __init__(self, incidents, volume):
        self.incidents = pd.DataFrame(incidents)
        self.volume = pd.DataFrame(volume)

    def snapshot_atual(self):
        return SimpleNamespace(nome="incidentes_atual.xlsx", atualizado_em=0)

    def auditoria(self):
        return self.incidents.copy()

    def carregar_volume(self):
        return self.volume.copy()


def test_dashboard_shows_only_known_financial_sum_with_partial_coverage():
    known = {**row("A", valor="100,00"), "COBERTURA_XML": "PROCESSADO"}
    unknown = {**row("B", status="PENDENTE", valor=None),
               "COBERTURA_XML": "CAUSA_DESCONHECIDA"}
    service = IncidentesService(Repository([known, unknown], [row("A"), row("B")]))
    dashboard = service.dashboard()
    assert dashboard.kpis.xml_pendente == 1
    assert dashboard.kpis.valor_total_carga == 100.0
    assert dashboard.kpis.valor_total_carga_parcial is True
    assert service._numero_linha(pd.Series(unknown), ["VALOR_CARGA_CTE"]) is None
    zero = {**known, "VALOR_CARGA_CTE": "0,00"}
    assert IncidentesService(Repository([zero, unknown], [row("A"), row("B")])).dashboard().kpis.valor_total_carga == 0.0
    assert IncidentesService(Repository([unknown], [row("B")])).dashboard().kpis.valor_total_carga is None


def test_op930_volume_distinct_scope_period_and_oc11_separation():
    incidents = [
        row("A", valor="100,00"), row("A", grupo="G2", cliente="C2", codigo="011.0", valor="100,00"),
        row("B", status="PENDENTE", regra="OCORRENCIA_DIVERGENTE", valor="50,00"),
        row("C", codigo="54", valor="300,00"),
        row("D", status="NAO_DEBITO", regra="TERMO_ANULA_DEBITO"),
        row("E", regra="OUTRA"),
    ]
    volume = [row("A"), row("A", grupo="G2", cliente="C2"), row("B"), row("C"),
              row("D"), row("E"), row("F")]
    service = IncidentesService(Repository(incidents, volume))
    all_data = service.dashboard()
    assert all_data.kpis.total_ctrcs == 5
    assert all_data.kpis.total_ctrcs_volume_op930 == 6
    assert all_data.kpis.indice_incidencia_op930 == 83.33
    assert all_data.confirmed_debits_oc11_total == 2
    assert all_data.confirmed_debits_oc11_valor_carga == 100.0
    assert [item.ctrc for item in all_data.confirmed_debits_oc11] == ["A", "A"]
    assert [item.ctrc for item in all_data.attention_records] == ["B"]

    selected = service.dashboard(DashboardFilters(grupos_clientes=["G2"], clientes=["C2"]))
    assert selected.kpis.total_ctrcs_volume_op930 == 1
    assert selected.kpis.indice_incidencia_op930 == 100.0
    assert selected.confirmed_debits_oc11_total == 1
    assert selected.confirmed_debits_oc11_valor_carga == 100.0

    dated = service.dashboard(DashboardFilters(data_inicial=date(2026, 12, 10), data_final=date(2026, 12, 10)))
    assert dated.kpis.total_ctrcs_volume_op930 == 6
    assert dated.kpis.indice_incidencia_op930 == 83.33
    # Os demais cards continuam usando a data de ocorrência existente.
    assert dated.kpis.total_ctrcs == 0

    incidents[1]["VALOR_CARGA_CTE"] = "200,00"
    conflicting = IncidentesService(Repository(incidents, volume)).dashboard()
    assert conflicting.confirmed_debits_oc11_total == 2
    assert conflicting.confirmed_debits_oc11_valor_carga is None


def test_op930_volume_unavailable_when_missing_or_incompatible():
    incident = [row("A")]
    for volume in ([], [row("B")], [row("A"), row("")]):
        kpis = IncidentesService(Repository(incident, volume)).dashboard().kpis
        assert kpis.total_ctrcs_volume_op930 is None
        assert kpis.indice_incidencia_op930 is None
    service = IncidentesService(Repository(incident, [row("A"), row("B")]))
    filtered = service.dashboard(DashboardFilters(unidades=["CWB"]))
    assert filtered.kpis.total_ctrcs_volume_op930 == 2
    assert filtered.kpis.indice_incidencia_op930 == 50.0
    without_unit = pd.DataFrame([row("A"), row("B")]).drop(columns=["UNID_OCOR"])
    assert IncidentesService(Repository(incident, without_unit)).dashboard(
        DashboardFilters(unidades=["CWB"])
    ).kpis.indice_incidencia_op930 is None
    missing_date = pd.DataFrame([row("A")]).drop(columns=["EMISSAO_CTRC"])
    assert service._indicadores_volume_op930(
        missing_date, pd.DataFrame([row("A")]), DashboardFilters(data_inicial=date(2026, 12, 10))
    ) == (None, None)
    missing_client = pd.DataFrame([row("A")]).drop(columns=["NOME_PAGADOR"])
    assert service._indicadores_volume_op930(
        pd.DataFrame(incident), missing_client, DashboardFilters(clientes=["C1"])
    ) == (None, None)


def test_volume_repository_uses_published_path_and_missing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("INCIDENTES_VOLUME_DATA_DIR", str(tmp_path / "volume"))
    repo = IncidentesRepository(snapshots_dir=str(tmp_path / "snapshots"))
    assert repo.carregar_volume().empty
    current = tmp_path / "volume" / "current"
    current.mkdir(parents=True)
    pd.DataFrame([row("A"), row("00123")]).to_excel(current / "volume_atual.xlsx", index=False)
    assert repo.carregar_volume()["CTRC"].tolist() == ["A", "00123"]
    time.sleep(0.02)
    (tmp_path / "snapshots" / "incidentes_atual.xlsx").write_bytes(b"snapshot-publicado-depois")
    assert repo.carregar_volume().empty
    from modules.incidentes.volume_publisher import VolumePublisher
    source = tmp_path / "novo_volume.xlsx"
    pd.DataFrame([row("A")]).to_excel(source, index=False)
    VolumePublisher(base_dir=tmp_path / "volume").publish(source)
    assert repo.carregar_volume()["CTRC"].tolist() == ["A"]
    (current / "volume_atual.xlsx").write_bytes(b"volume corrompido")
    assert repo.carregar_volume().empty


def test_volume_repository_caches_published_version_and_returns_copies(tmp_path, monkeypatch):
    monkeypatch.setenv("INCIDENTES_VOLUME_DATA_DIR", str(tmp_path / "volume"))
    repo = IncidentesRepository(snapshots_dir=str(tmp_path / "snapshots"))
    current = tmp_path / "volume" / "current"
    current.mkdir(parents=True)
    path = current / "volume_atual.xlsx"
    pd.DataFrame([row("A")]).to_excel(path, index=False)
    original = pd.read_excel
    reads = []

    def counted(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(pd, "read_excel", counted)
    first = repo.carregar_volume()
    first.loc[0, "CTRC"] = "alterado"
    assert repo.carregar_volume()["CTRC"].tolist() == ["A"]
    assert len(reads) == 1
    pd.DataFrame([row("B"), row("C")]).to_excel(path, index=False)
    assert repo.carregar_volume()["CTRC"].tolist() == ["B", "C"]
    assert len(reads) == 2
    repo.limpar_cache()
    assert repo.carregar_volume()["CTRC"].tolist() == ["B", "C"]
    assert len(reads) == 3


def test_oc11_table_follows_attention_with_same_columns_and_renderer():
    root = Path(__file__).resolve().parents[1]
    html = (root / "modules/incidentes/templates/dashboard.html").read_text(encoding="utf-8")
    attention = html.index('id="attentionTitle"')
    confirmed = html.index('id="oc11Title"')
    assert attention < confirmed
    def headers(section):
        head = re.search(r"<thead>(.*?)</thead>", section, re.S).group(1)
        return [" ".join(unescape(label).split()) for label in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)]
    assert headers(html[attention:confirmed]) == headers(html[confirmed:])
    assert html.count('class="table-responsive attention-table-scroll"') >= 2
    javascript = (root / "modules/incidentes/static/dashboard.js").read_text(encoding="utf-8")
    assert "data.confirmed_debits_oc11 || []" in javascript
    assert "elements.oc11TableBody" in javascript
