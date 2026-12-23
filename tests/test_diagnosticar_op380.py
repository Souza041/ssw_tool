import re
from types import SimpleNamespace

import pytest

from modules.local_agent.config import OP380_WRITE
from modules.local_agent.ssw_tasks import validate_ssw_payload
from operations.op380 import (
    BudgetRejected, BudgetUnitMismatch, UNCREATED_BUDGET, checked_grid, consult, parse_grid, prepare_write, simulation,
    write_unit_once,
)
from scripts.diagnosticar_op380 import ReadOnlyClient, diagnose
from tests.test_op380 import grid, xml


class Portal:
    def __init__(self, label="FILIAL", change=lambda body: body):
        self.label, self.change, self.unit, self.sent = label, change, None, []

    def post(self, path, data, retries):
        self.sent.append((path, data.get("act")))
        if path.endswith("menu01"):
            self.unit, body = data["f2"], b"<input type=hidden name=web_body>"
        elif data.get("act") == "ENV":
            body = self.change(xml(grid(), self.unit))
        else:
            body = (f'<input name="ano_busca" value="26"><input name="unid_busca" value="{self.unit}">'
                    f'<input name="unidadeunid_busca" value="{self.label}"><input name="ano_replica" value="26">'
                    ).encode("iso-8859-1")
        return SimpleNamespace(content=body, status_code=200)


@pytest.mark.parametrize("portal,reason,detail", [
    (Portal("FILIAL SÃO PAULO"), "rotulo_com_acento", ""),
    (Portal(change=lambda b: b.replace(b'value="44"', b'value=""')), "identidade_invalida", "orçamento: vazio"),
    (Portal(change=lambda b: b.replace(b'name="seq_orcamento"', b'name="x"')), "campos_ausentes", "seq_orcamento"),
    (Portal(change=lambda b: b.replace(b'name="ano" value="27"', b'name="ano" value="26"')), "exercicio_divergente", "26"),
    (Portal(change=lambda b: b.replace(b"10,00", b"10.0")), "linha_invalida", "linha 1, JAN: 99.9"),
    (Portal(change=lambda b: b.replace(b"Outro", b"P&D")), "xml_invalido", "linha 1"),
    (Portal(change=lambda b: b.replace(b"xmlsr", b"outra")), "grade_ausente", "0"),
    (Portal(change=lambda b: b[:b.index(b"<r>")] + b[b.index(b"</rs>"):]), "quantidade_eventos", "0"),
])
def test_diagnosis_names_the_exact_rejection_without_values(portal, reason, detail):
    saved = []
    entry = diagnose(portal, ["GRU"], 2027, lambda *item: saved.append(item))[0]
    assert (entry["resultado"], entry["motivo"]) == ("REJEITADA", reason)
    assert entry["detalhe"].startswith(detail)
    assert "FILIAL" not in str(entry) and "10,00" not in str(entry)
    assert [item[1] for item in saved] == [step["etapa"] for step in entry["etapas"]]


def test_diagnosis_accepts_valid_grid_and_blocks_any_write():
    portal = Portal()
    entry = diagnose(portal, ["MTZ"], 2027, lambda *_: None)[0]
    assert entry["resultado"] == "ACEITA" and entry["etapas"][2]["eventos"] == 2
    assert entry["etapas"][2]["unidade_exibida"] == ["MTZ"]
    before = len(portal.sent)
    for data in ({"act": "SRENV|1"}, {"act": "DUP"}, {"act": "REP"}):
        with pytest.raises(RuntimeError, match="somente leitura"):
            ReadOnlyClient(portal, lambda *_: None).post("/bin/ssw1155", data, retries=1)
    assert len(portal.sent) == before


def uncreated(body, value="0", budget="0"):
    """Resposta real de BTR/GRU e BTR/MDZ em 2027: sequência 0 e "0" em todos os meses."""
    body = re.sub(rb"(<f(?:[2-9]|1[0-3])>)[^<]*", rb"\g<1>" + value.encode(), body)
    return body.replace(b'value="44"', f'value="{budget}"'.encode())


def test_uncreated_budget_is_read_as_zero_only_in_its_exact_form():
    read = consult(Portal(change=uncreated), "GRU", 2027)
    assert read["budget"] == "0" and read["branch"] == "2"
    assert all(row[2:14] == [",00"] * 12 for row in read["rows"])
    assert [row[14] for row in read["rows"]] == ["5701", "6000"]
    for change in (
        lambda b: uncreated(b, budget="44"),  # Orçamento criado nunca devolve "0" sem decimais.
        lambda b: uncreated(b, value="5"),
        lambda b: uncreated(b).replace(b"<f3>0", b"<f3>1", 1),
        lambda b: uncreated(b).replace(b"<f3>0", b"<f3>,00", 1),
    ):
        with pytest.raises(BudgetRejected) as failure:
            consult(Portal(change=change), "GRU", 2027)
        assert failure.value.reason == "linha_invalida"
    # Exercício e filial continuam conferidos no orçamento não criado.
    with pytest.raises(BudgetRejected, match="exercício"):
        consult(Portal(change=lambda b: uncreated(b).replace(b'name="ano" value="27"', b'name="ano" value="26"')),
                "GRU", 2027)
    with pytest.raises(BudgetUnitMismatch):
        consult(Portal(change=lambda b: uncreated(b).replace(b">GRU<", b">MTZ<")), "GRU", 2027)


def test_uncreated_budget_can_be_simulated_but_never_written():
    before = consult(Portal(change=uncreated), "GRU", 2027)
    preview = simulation({"5701": ["Evento", "1.01", *(["0.00"] * 11)]}, before)
    assert preview["errors"] == [UNCREATED_BUDGET] and preview["changes"][0]["expected"] == "1.01"
    session = SimpleNamespace(post=lambda *a, **k: pytest.fail("POST financeiro"))
    client = SimpleNamespace(session=session, post=lambda *a, **k: pytest.fail("Consulta"))
    with pytest.raises(ValueError, match="ainda não foi criado"):
        write_unit_once(client, "GRU", 2027, before, preview["expected"])
    with pytest.raises(ValueError, match="ainda não foi criado"):
        prepare_write(before, preview["expected"], ["0,00"] * 12, "1")
    payload = dict(dominio="BTR", usuario="ana", unidade="MTZ", session_binding="z" * 48, unidade_relatorio="GRU",
                   ano="2027", run="a" * 32, preview="b" * 64, before=before, expected=preview["expected"])
    with pytest.raises(ValueError, match="ainda não foi criado"):
        validate_ssw_payload(OP380_WRITE, payload)


def test_rejection_is_still_a_value_error():
    with pytest.raises(ValueError):
        parse_grid("", 2027)
    with pytest.raises(BudgetRejected) as failure:
        checked_grid({**grid(), "rows": grid()["rows"] + [grid()["rows"][0]]})
    assert failure.value.reason == "evento_repetido"
    assert consult(Portal(), "MTZ", 2027) == grid()
