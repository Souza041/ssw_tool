import re
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest

from modules.local_agent.config import OP380_WRITE
from modules.local_agent.ssw_tasks import validate_ssw_payload
from operations.op380 import (
    MONTHS, amount, expected_after_save, BudgetRejected, BudgetUnitMismatch, checked_grid, consult, parse_grid, prepare_write, saved_as_proposed, simulation,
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


TOTALS = "".join(f'<input name="tot_{m.lower()}" value="{{{i}}}">' for i, m in enumerate(MONTHS))


class FirstWritePortal(Portal):
    """SSW simulado: o primeiro SRENV cria o orçamento, como a BTR/MTZ mostra depois de criada."""

    def __init__(self, outcome="cria"):
        super().__init__(change=self.render)
        self.outcome, self.saved, self.payloads = outcome, None, []
        self.base_url, self.timeout, self.session = "https://exemplo.invalid", 5, SimpleNamespace(post=self.save)

    def render(self, _):
        body, totals = uncreated(xml(grid(), self.unit)), ["0,00"] * 12
        if self.saved:
            rows = [[r[0], r[1], *self.saved[r[14]], r[14]] for r in grid()["rows"]]
            if self.outcome == "altera_filial":
                body = body.replace(b'name="cod_fil_pgto" value="2"', b'name="cod_fil_pgto" value="3"')
            for row in rows:
                old = f"<r><f0>{row[0]}</f0>".encode()
                start = body.index(old)
                end = body.index(b"</r>", start) + 4
                body = body[:start] + b"<r>" + "".join(f"<f{i}>{v}</f{i}>" for i, v in enumerate(row)).encode() + b"</r>" + body[end:]
            body = body.replace(b'name="seq_orcamento" value="0"', b'name="seq_orcamento" value="752"')
            totals = [f"{sum(amount(r[i]) for r in rows):.2f}".replace(".", ",") for i in range(2, 14)]
        return body + TOTALS.format(*totals).encode()

    def save(self, url, data, timeout, allow_redirects):
        self.payloads.append(data)
        fields = dict(parse_qsl(data.decode("ascii"), keep_blank_values=True))
        assert (fields["seq_orcamento"], fields["ano"], fields["cod_fil_pgto"]) == ("0", "27", "2")
        if self.outcome != "ignora":
            self.saved = {}
            for line in fields["act"].split("|")[1:]:
                seq, *cells = line.split("@")
                touched = any(cell != "0" for cell in cells)
                self.saved[seq] = [(",00" if cell == "0" else cell) if touched else "" for cell in cells]
            if self.outcome == "valor_errado":
                self.saved["5701"][0] = "9,99"
            if self.outcome == "valor_extra":
                self.saved["6000"][5] = "0,01"
        if self.outcome == "resposta_perdida":
            raise TimeoutError
        return SimpleNamespace(status_code=200)


def first_preview():
    before = consult(Portal(change=uncreated), "MDZ", 2027)
    return before, simulation({"5701": ["Evento", "0.01", *(["0.00"] * 11)]}, before)


@pytest.mark.parametrize("outcome,state", [
    ("cria", "CONFIRMADA"), ("resposta_perdida", "CONFIRMADA"), ("ignora", "NAO_CONFIRMADA"),
    ("valor_errado", "DIVERGENTE"), ("valor_extra", "DIVERGENTE"), ("altera_filial", "DIVERGENTE"),
])
def test_first_write_posts_once_and_reconciles_the_new_budget(outcome, state):
    before, preview = first_preview()
    assert preview["errors"] == []
    portal = FirstWritePortal(outcome)
    result = write_unit_once(portal, "MDZ", 2027, before, preview["expected"])
    assert result["op380_write_state"] == state and len(portal.payloads) == 1
    act = parse_qsl(portal.payloads[0].decode("ascii"))[0][1]
    # Célula intocada volta exatamente como veio ("0"); só a editada muda.
    assert act == "SRENV|5701@0,01" + "@0" * 11 + "|6000" + "@0" * 12
    assert result["op380_grid"]["budget"] == ("0" if outcome == "ignora" else "752")
    if state == "CONFIRMADA":
        # A prévia sem número expira se o orçamento já existir: nenhum segundo POST.
        again = write_unit_once(portal, "MDZ", 2027, before, preview["expected"])
        assert again["op380_write_state"] == "SIMULACAO_EXPIRADA" and len(portal.payloads) == 1


def test_first_write_never_accepts_missing_event_or_changed_identity():
    before, preview = first_preview()
    saved = {**preview["expected"], "budget": "752"}
    assert saved_as_proposed(before, preview["expected"], saved)
    for change in ({"budget": "0"}, {"year": "28"}, {"branch": "9"}, {"rows": saved["rows"][:1]},
                   {"rows": [saved["rows"][0], [*saved["rows"][1][:14], "6001"]]},
                   {"rows": [saved["rows"][0], ["6000", "Outra descrição", *saved["rows"][1][2:]]]}):
        assert not saved_as_proposed(before, preview["expected"], {**saved, **change})
    missing = simulation({"5506": ["CBS", "40500.00", *(["0.00"] * 11)]}, before)
    assert missing["errors"] == ["Evento 5506 ausente no SSW com acréscimo previsto."]
    payload = dict(dominio="BTR", usuario="ana", unidade="MTZ", session_binding="z" * 48, unidade_relatorio="MDZ",
                   ano="2027", run="a" * 32, preview="b" * 64, before=before, expected=preview["expected"])
    assert validate_ssw_payload(OP380_WRITE, payload)["before"]["budget"] == "0"
    with pytest.raises(ValueError):  # Sem acréscimo nenhum, como na GRU só com o evento ausente.
        prepare_write(before, missing["expected"], ["0,00"] * 12, "1")


def test_existing_budget_bytes_and_comparison_do_not_change():
    before = grid()
    expected = simulation({"5701": ["Evento", "1.01", *(["0.00"] * 11)]}, before)["expected"]
    _, payload, _ = prepare_write(before, expected, ["10,00", *(["0,00"] * 11)], "1")
    act = parse_qsl(payload.decode("ascii"))[0][1]
    assert act == "SRENV|5701@11,01" + "@" * 11 + "|6000@@0,00" + "@" * 10
    # Em orçamento existente, número novo ou zero no lugar de vazio continuam divergentes.
    saved = expected_after_save(before, expected)
    assert saved_as_proposed(before, expected, saved)
    assert not saved_as_proposed(before, expected, {**saved, "budget": "45"})
    zeroed = {**saved, "rows": [[v or ",00" for v in row] for row in saved["rows"]]}
    assert not saved_as_proposed(before, expected, zeroed)


def test_rejection_is_still_a_value_error():
    with pytest.raises(ValueError):
        parse_grid("", 2027)
    with pytest.raises(BudgetRejected) as failure:
        checked_grid({**grid(), "rows": grid()["rows"] + [grid()["rows"][0]]})
    assert failure.value.reason == "evento_repetido"
    assert consult(Portal(), "MTZ", 2027) == grid()
