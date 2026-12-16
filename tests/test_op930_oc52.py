"""OC52 percorre o fluxo genérico sem receber regra financeira implícita."""

import pandas as pd

from operations.op930.parser import OCORRENCIAS_INTERESSE, tratar_op930
from operations.incidentes.debit_validator import CODIGOS_DEBITO_CONFIRMADO
from operations.incidentes.analytics import gerar_ranking_ocorrencias
from modules.incidentes.filters import gerar_todas_opcoes_filtro


def test_oc52_is_extracted_and_uses_report_description(tmp_path):
    assert "52" in OCORRENCIAS_INTERESSE
    assert "52" not in CODIGOS_DEBITO_CONFIRMADO
    source = tmp_path / "op930.xlsx"
    pd.DataFrame({
        "CTRC": ["AAA123456-1", "AAA123457-1"],
        "COD_OCOR": ["052", "99"],
        "DESCRICAO_OCORRENCIA": ["Descrição oficial recebida da OP930", "Outra"],
    }).to_excel(source, index=False)
    rows = tratar_op930(source, "Grupo", "12345678000199")
    assert rows["CTRC"].tolist() == ["AAA123456-1"]
    assert rows["_OC_NORMALIZADA"].tolist() == ["52"]
    assert rows["DESCRICAO_OCORRENCIA"].tolist() == ["Descrição oficial recebida da OP930"]
    options = gerar_todas_opcoes_filtro(rows)["codigos_ocorrencia"]
    assert any("52" in str(option) for option in options)
    ranking = gerar_ranking_ocorrencias(rows)
    assert "52 - Descrição oficial recebida da OP930" in ranking.to_string()
