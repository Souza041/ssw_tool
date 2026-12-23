from copy import deepcopy
from decimal import Decimal
from io import BytesIO
import os
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest
from starlette.middleware.sessions import SessionMiddleware

from modules.local_agent.repository import LocalAgentRepository
from modules.local_agent.config import OP380_AUTHORIZE, OP380_TASK, OP380_WRITE
from modules.local_agent.delegation import individual_permission_ceiling
from modules.local_agent.ssw_tasks import validate_ssw_payload
from modules.op380_repository import BudgetRuns
from operations.op380 import (
    MONTHS, TASK, UNITS, captured_form, consult, controlled_preview, encode_captured_form,
    expected_after_save, import_workbook, read_workbook, same_grid, simulation,
)
from web import op380


def test_financial_permission_requires_explicit_delegation(monkeypatch):
    monkeypatch.setenv("NEXUS_SSW_DELEGATION_ENABLED", "true")
    monkeypatch.setenv("NEXUS_SSW_DELEGATED_TASKS", OP380_TASK)
    settings = SimpleNamespace(pairing_enabled=True,
                               allowed_tasks=frozenset({OP380_TASK, OP380_AUTHORIZE, OP380_WRITE}),
                               paired_tasks=frozenset({OP380_TASK, OP380_AUTHORIZE, OP380_WRITE}))
    ceiling = individual_permission_ceiling(settings)
    assert {OP380_TASK, OP380_AUTHORIZE} <= ceiling
    assert OP380_WRITE not in ceiling
    monkeypatch.setenv("NEXUS_SSW_DELEGATED_TASKS", f"{OP380_TASK},{OP380_WRITE}")
    assert OP380_WRITE in individual_permission_ceiling(settings)


def workbook(invalid=None):
    book = Workbook()
    book.remove(book.active)
    for unit in UNITS:
        sheet = book.create_sheet(f"{unit} Orç 2027")
        sheet.append([None] * 9 + [unit])
        sheet.append(["EVENTO", "DESCRIÇÃO DO EVENTO", *[f"{m}/27 PREV." for m in MONTHS], "JAN/27 REAL"])
        sheet.append([5701, "Evento", invalid if unit == "CWB" and invalid is not None else 1.005, *([0] * 11), 800])
    book.create_sheet("Consolidado 2027")
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def grid(*, divergent_ids=False):
    return {"budget": "44", "branch": "2", "year": "27",
            "rows": [["5701", "Evento", "10,00", *([""] * 11), "9999" if divergent_ids else "5701"],
                     ["6000", "Outro", "", "0,00", *([""] * 10), "6000"]]}


def xml(data, unit="CWB"):
    rows = "".join("<r>" + "".join(f"<f{i}>{value}</f{i}>" for i, value in enumerate(row)) + "</r>"
                   for row in data["rows"])
    return (f'<div class=texto>Unidade:</div><div class=data>{unit}</div>'
            + '<xml id="xmlsr"><rs>' + rows + '</rs></xml><input name="ano" value="27">'
            + f'<input name="seq_orcamento" value="{data["budget"]}"><input name="cod_fil_pgto" value="{data["branch"]}">').encode("ascii")


def test_workbook_all_units_decimal_and_invalid_formulas():
    _, units = import_workbook(workbook(), 2027)
    assert tuple(units) == UNITS
    assert units["CWB"]["records"]["5701"][1:] == ["1.01", *(["0.00"] * 11)]
    _, bad = import_workbook(workbook("=25"), 2027)
    assert "fórmula sem valor calculado" in bad["CWB"]["errors"][0]
    _, bad = import_workbook(workbook(-0.01), 2027)
    assert "negativo" in bad["CWB"]["errors"][0]


def mdz_workbook(title="ROD MDZ Orç 2027", code=5701):
    """Reproduz a aba da MDZ: título na linha 1, cabeçalho na 5, evento na coluna E e PREV./REAL/VAR. por mês."""
    book = Workbook()
    sheet = book.active
    sheet.title = title
    sheet["B1"] = "ROD MDZ – Orçamento 2027"
    sheet["E5"], sheet["G5"] = "EVENTO", "DESCRIÇÃO DO EVENTO"
    sheet["E6"], sheet["F6"], sheet["G6"] = code, "Custos Fixos", "Despesas"
    for index, month in enumerate(MONTHS):
        column = 16 + 3 * index
        for offset, (label, value) in enumerate((("PREV.", 100 + index), ("REAL", 7), ("VAR. %", 0.5))):
            sheet.cell(5, column + offset, f"{month}/27 {label}")
            sheet.cell(6, column + offset, value)
    sheet["AZ5"], sheet["AZ6"] = "TOTAL 2027 (PREV.)", 999999
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def test_mdz_only_workbook_maps_event_column_and_prev_months():
    for title in ("ROD MDZ Orç 2027", "MDZ Orç 2027"):
        _, units = import_workbook(mdz_workbook(title), 2027)
        assert units == {"MDZ": {"errors": [], "records": {
            "5701": ["Despesas", *(f"{100 + i}.00" for i in range(12))]}}}
    with pytest.raises(ValueError, match="de BTR do exercício.*pertence a ROD/MDZ"):
        import_workbook(mdz_workbook(), 2027, "BTR")
    with pytest.raises(ValueError, match="Nenhuma aba"):
        import_workbook(mdz_workbook(), 2028)
    with pytest.raises(ValueError, match="diverge do cabeçalho"):
        import_workbook(mdz_workbook("ROD XYZ Orç 2027"), 2027)
    with pytest.raises(ValueError, match="inválido"):
        import_workbook(domain_workbook(("XYZ Orç 2027", "XYZ – Orçamento 2027", "XYZ", 1)), 2027)


def domain_workbook(*sheets, hidden=()):
    """Abas no modelo da BTR: título do domínio em B1, filial em J1 e eventos a partir da coluna E."""
    book = Workbook()
    book.remove(book.active)
    for title, heading, branch, value in sheets:
        sheet = book.create_sheet(title)
        sheet["B1"], sheet["J1"] = heading, branch
        sheet["E5"], sheet["G5"] = "EVENTO", "DESCRIÇÃO DO EVENTO"
        sheet["E6"], sheet["G6"] = 5701, "Despesas"
        for index, month in enumerate(MONTHS):
            sheet.cell(5, 16 + index, f"{month}/27 PREV.")
            sheet.cell(6, 16 + index, value if index == 0 else 0)
        if title in hidden:
            sheet.sheet_state = "hidden"
    out = BytesIO()
    book.save(out)
    return out.getvalue()


BTR_SHEETS = (
    ("Consolidado 2027", "BTR – Consolidado", None, 900), ("BTR Orç 2027", "BTR – Orçamento 2027", None, 900),
    ("MDZ Orç 2027", "BTR – Orçamento 2027 por evento (R$)", "<>GRU", 10.10),
    ("BTR GRU Base 2026", "BTR GRU – Base 2026", None, 900), ("MDZ Orç 2026", "BTR – Orçamento 2026", None, 900),
    ("MTZ Orç 2027", "BTR – Orçamento 2027 por evento (R$)", "<>GRU", 20.20),
    ("BTR GRU Orç 2027", "BTR GRU – Orçamento 2027 por evento (R$)", "GRU", 30.30),
    ("ROD MDZ Orç 2027", "ROD MDZ – Orçamento 2027 por evento (R$)", None, 40.40),
)


def test_multi_domain_workbook_imports_only_the_authenticated_domain():
    raw = domain_workbook(*BTR_SHEETS, hidden={"ROD MDZ Orç 2027"})
    january = lambda units: {unit: data["records"]["5701"][1] for unit, data in units.items()}
    _, units, ignored = read_workbook(raw, 2027, "BTR")
    assert january(units) == {"MDZ": "10.10", "MTZ": "20.20", "GRU": "30.30"}
    assert len(ignored) == 2 and "consolidado de BTR" in ignored[0] and "pertence a ROD/MDZ" in ignored[1]
    _, units, ignored = read_workbook(raw, 2027, "ROD")
    assert january(units) == {"MDZ": "40.40"}
    assert [unit for unit in ("MDZ", "MTZ", "GRU") if any(f"pertence a BTR/{unit}" in text for text in ignored)
            ] == ["MDZ", "MTZ", "GRU"]


def test_sheet_without_domain_stays_rod_and_never_feeds_btr():
    _, units, ignored = read_workbook(workbook(), 2027, "ROD")
    assert tuple(units) == UNITS and ignored == []
    with pytest.raises(ValueError, match="Nenhuma aba operacional de BTR.*pertence a ROD/CWB"):
        read_workbook(workbook(), 2027, "BTR")


@pytest.mark.parametrize("title,heading,branch,issue", [
    ("ROD MDZ Orç 2027", "BTR – Orçamento 2027", None, "domínio"),
    ("BTR GRU Orç 2027", "ROD GRU – Orçamento 2027", "GRU", "domínio"),
    ("BTR GRU Orç 2027", "BTR – Orçamento 2027", "ROD", "domínio"),
    ("MDZ Orç 2027", "BTR GRU – Orçamento 2027", None, "unidade"),
    ("MDZ Orç 2027", "BTR – Orçamento 2027", "GRU", "unidade"),
    ("GRU Orç 2027", "BTR – Orçamento 2027", "<>GRU", "unidade"),
])
def test_real_domain_or_unit_mismatch_blocks_the_workbook(title, heading, branch, issue):
    for domain in ("ROD", "BTR"):
        with pytest.raises(ValueError, match=f"{issue} da aba .* diverge do cabeçalho"):
            read_workbook(domain_workbook((title, heading, branch, 1)), 2027, domain)


def test_duplicate_unit_in_the_same_domain_is_refused():
    raw = domain_workbook(("MDZ Orç 2027", "BTR – Orçamento 2027", None, 1),
                          ("BTR MDZ Orç 2027", "BTR MDZ – Orçamento 2027", None, 2))
    with pytest.raises(ValueError, match="duplicado"):
        read_workbook(raw, 2027, "BTR")


def test_upload_follows_the_session_domain_and_shows_what_was_ignored(tmp_path, monkeypatch):
    runs = BudgetRuns(LocalAgentRepository(tmp_path / "agent.db"))
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="example")
    app.include_router(op380.router)
    session = {}

    @app.get("/fixture-session")
    def fixture_session(request: Request):
        request.session["op380_csrf"] = "safe"
        return {"ok": True}

    def access(request, scope=TASK):
        domain = session["domain"]
        client = SimpleNamespace(dominio=domain, agent_id=f"agent-{domain.lower()}", session_binding="z" * 32,
                                 identity_payload=lambda: dict(dominio=domain, usuario="ana", unidade="CWB",
                                                               session_binding="z" * 32))
        return client, f"{domain.lower()}/ana", runs

    sent = []
    monkeypatch.setattr(op380, "access", access)

    def enqueue(task, payload, *, idempotency_key, target_agent_id, **_):
        sent.append(payload)
        return runs.repo.enqueue(task=task, payload=payload, max_attempts=1,
                                 idempotency_key=idempotency_key, target_agent_id=target_agent_id)

    monkeypatch.setattr(op380, "enqueue_ssw_task", enqueue)
    raw = domain_workbook(*BTR_SHEETS)
    with TestClient(app) as client:
        client.get("/fixture-session")

        def post(action, units=()):
            return client.post("/op380/importar", data={"csrf": "safe", "year": 2027, "units": list(units), "action": action},
                               files={"workbook": ("BTR.xlsx", raw)}, follow_redirects=False)

        session["domain"] = "BTR"
        seen = post("inspect").json()
        assert (seen["domain"], seen["units"]) == ("BTR", ["MDZ", "MTZ", "GRU"]) and len(seen["ignored"]) == 2
        location = post("import", seen["units"]).headers["location"]
        assert post("import", seen["units"]).headers["location"] == location  # Mesma importação, sem duplicar.
        assert len(sent) == 3 and {item["dominio"] for item in sent} == {"BTR"}
        page = client.get(location).text
        assert "BTR · Exercício 2027" in page and "pertence a ROD/MDZ" in page and "40.40" not in page
        session["domain"] = "ROD"
        assert client.get(location).status_code == 404
        assert post("import", ["MTZ"]).status_code == 422
        other = post("import", ["MDZ"]).headers["location"]
        assert other != location and sent[-1]["dominio"] == "ROD"
        record = runs.get(other.rsplit("/", 1)[1], "rod/ana")
        assert record["company"] == "ROD"
        assert record["units"][0]["body"]["records"]["5701"][1] == "40.40"


def test_simulation_keeps_other_cells_and_distinct_seq_and_blocks_missing():
    _, units = import_workbook(workbook(), 2027)
    records = units["CWB"]["records"]
    before = grid(divergent_ids=True)
    result = simulation(records, before)
    assert result["expected"]["rows"][0][2] == "11,01"
    assert result["expected"]["rows"][0][14] == "9999"
    assert result["expected"]["rows"][1] == before["rows"][1]
    formatted = deepcopy(before)
    formatted["rows"][0][2] = "010,00"
    assert same_grid(formatted, before)
    formatted["rows"][1][2] = "0,00"
    assert not same_grid(formatted, before)
    assert simulation({"999": records["5701"]}, before)["errors"]
    duplicated = deepcopy(before)
    duplicated["rows"].append(before["rows"][0])
    with pytest.raises(ValueError, match="ambíguo"):
        simulation(records, duplicated)
    assert captured_form(result["expected"], "123")[0][1].startswith("SRENV|9999@")


def test_protocol_opens_consults_but_only_offline_codec_builds_save():
    calls = []
    opening = (b'<input name="unid_busca" value="CWB"><input name="ano_busca" value="26">'
               b'<input name="unidadeunid_busca" value="UNIDADE"><input name="ano_replica" value="26">')
    def post(path, data, retries):
        calls.append((path, data, retries))
        return SimpleNamespace(content=xml(grid()) if data.get("act") == "ENV" else opening)
    current = consult(SimpleNamespace(post=post), "CWB", 2027)
    assert current == grid()
    assert [x[1].get("act") for x in calls] == ["TRO", None, "ENV"]
    assert list(calls[-1][1]) == ["act", "ano_busca", "unid_busca", "unidadeunid_busca", "ano_replica", "dummy"]
    assert consult(SimpleNamespace(post=post), "CWB", 2027, without_replica=True) == current
    assert list(calls[-1][1]) == ["act", "ano_busca", "unid_busca", "unidadeunid_busca", "dummy"]
    candidate = captured_form(current, "123")
    assert candidate[0][1].startswith("SRENV|5701@10,00@")
    assert [v for k, v in candidate if not k] == ["10,00", "0,00"]
    assert ("tot_jan", "10,00") in candidate
    assert encode_captured_form(candidate).startswith(b"act=SRENV|5701@10%2C00@")
    with pytest.raises(ValueError, match="unidade"):
        consult(SimpleNamespace(post=post), "MTZ", 2027)


@pytest.mark.parametrize("unit", UNITS)
def test_each_unit_has_separate_read_selection_and_response_validation(unit):
    data = grid()
    data["branch"] = str(UNITS.index(unit) + 1)
    data["budget"] = str(100 + UNITS.index(unit))
    def post(path, payload, retries):
        if path == "/bin/menu01":
            assert payload["act"] == "TRO" and payload["f2"] == unit
        if payload.get("act") == "ENV":
            assert payload["unid_busca"] == unit
            return SimpleNamespace(content=xml(data, unit))
        return SimpleNamespace(content=(f'<input name="unid_busca" value="{unit}"><input name="ano_busca" value="26">'
                                        '<input name="unidadeunid_busca" value="FILIAL"><input name="ano_replica" value="26">').encode())
    assert consult(SimpleNamespace(post=post), unit, 2027) == data
    def wrong_result(path, payload, retries):
        if payload.get("act") == "ENV":
            return SimpleNamespace(content=xml(data, "GRU" if unit != "GRU" else "CWB"))
        return post(path, payload, retries)
    with pytest.raises(ValueError, match="grade retornada"):
        consult(SimpleNamespace(post=wrong_result), unit, 2027)


def test_absent_zero_is_informative_and_exclusive_ssw_cells_are_preserved():
    current = grid()
    records = {"5105": ["Exclusivo da planilha", *(["0.00"] * 12)],
               "5701": ["Evento", "1.00", *(["0.00"] * 11)]}
    preview = simulation(records, current)
    assert preview["warnings"] and not preview["errors"]
    assert preview["exclusive"] == [
        {"source": "Planilha", "event": "5105", "description": "Exclusivo da planilha", "months": ["0.00"] * 12},
        {"source": "SSW", "event": "6000", "description": "Outro", "months": current["rows"][1][2:14]},
    ]
    assert preview["expected"]["rows"][1] == current["rows"][1]
    records["5105"][-1] = "0.01"
    assert simulation(records, current)["errors"] == ["Evento 5105 ausente no SSW com acréscimo previsto."]


def test_offline_materialization_only_adds_anonymous_cells_for_new_line():
    current = grid()
    current["rows"][1][3] = ""
    imported = {"6000": ["Outro", "0.00", "1234.56", *(["0.00"] * 10)]}
    preview = simulation(imported, current)
    expected = preview["expected"]
    assert expected["rows"][1][2:14] == ["", "1234,56", *([""] * 10)]
    original = captured_form(current, "1")
    materialized = captured_form(expected, "1", recalculated=("FEV",))
    assert sum(not name for name, _ in original) == 1
    assert sum(not name for name, _ in materialized) == 2
    assert ("tot_fev", "1234,56") in materialized
    assert ("", "1.234,56") in materialized
    assert len(materialized[0][1].split("|")) == len(original[0][1].split("|"))


def test_native_page_controls_anonymous_inputs_but_not_act_or_original_totals():
    current = grid(divergent_ids=True)
    current["rows"] += [[str(8000 + i), "Evento", *([""] * 12), str(9000 + i)] for i in range(101)]
    current["rows"][-1][2] = "1.234,56"
    totals = ["1.244,56", "0,00", *([""] * 10)]
    first = captured_form(current, "1", initial_totals=totals, page=0)
    second = captured_form(current, "1", initial_totals=totals, page=1)
    assert first[0] == second[0]
    assert first[0][1].endswith("|9100@1.234,56" + "@" * 11)
    assert [v for k, v in first if not k] == ["10,00", "0,00"]
    assert [v for k, v in second if not k] == ["1.234,56"]
    assert first[1:3] == second[1:3] == [("tot_jan", "1.244,56"), ("tot_fev", "0,00")]


def test_controlled_preview_changes_only_one_cell_and_calculates_exact_total():
    current = grid(divergent_ids=True)
    totals = ["10,00", *(["0,00"] * 11)]
    snapshot, payload = controlled_preview(current, "6000", "JAN", "1234.56", "1", initial_totals=totals)
    assert snapshot["before"] == current
    assert snapshot["expected"]["rows"][0] == current["rows"][0]
    assert snapshot["expected"]["rows"][1][2] == "1.234,56"
    assert b"tot_jan=1244%2C56" in payload
    assert b"&=1.234%2C56&=0%2C00" in payload
    assert len(snapshot["changes"]) == 1
    _, large = controlled_preview(current, "6000", "JAN", "1234567.89", "1", initial_totals=totals)
    assert b"tot_jan=1234577%2C89" in large
    with pytest.raises(ValueError, match="acréscimo positivo"):
        controlled_preview(current, "6000", "JAN", "0", "1", initial_totals=totals)
    with pytest.raises(ValueError, match="não existe"):
        controlled_preview(current, "1234", "JAN", "1", "1", initial_totals=totals)
    with pytest.raises(ValueError, match="totais originais"):
        controlled_preview(current, "6000", "JAN", "1", "1", initial_totals=["11,00", *totals[1:]])


def test_post_save_materializes_only_edited_empty_event_without_changing_payload():
    before = grid(divergent_ids=True)
    before["rows"] += [["7000", "Vazio intacto", *([""] * 12), "8000"],
                       ["8001", "Evento para editar", *([""] * 12), "8010"]]
    snapshot, payload = controlled_preview(before, "8001", "JAN", "0.01", "1",
                                           initial_totals=["10,00", *(["0,00"] * 11)])
    expected = snapshot["expected"]
    assert expected["rows"][:3] == before["rows"][:3]
    assert expected["rows"][3][2:14] == ["0,01", *(["0,00"] * 11)]
    assert b"|8010@0%2C01" + b"@" * 11 + b"&tot_jan" in payload
    assert before["rows"][3][2:14] == [""] * 12

    observed = deepcopy(expected)
    observed["rows"].reverse()
    observed["rows"][0][3] = "00,00"
    assert same_grid(observed, expected)
    observed["rows"][0][14] = "8011"
    assert not same_grid(observed, expected)

    observed = deepcopy(expected)
    observed["rows"][2][2] = "0,00"
    assert not same_grid(observed, expected)
    observed = deepcopy(expected)
    observed["rows"][3][3] = ""
    assert not same_grid(observed, expected)

    partial = deepcopy(before)
    partial["rows"][1][2] = "0,01"
    assert expected_after_save(before, partial) == partial


def test_financial_reconciliation_reports_every_real_grade_difference(tmp_path, monkeypatch, capsys):
    from modules.local_agent import windows_credentials
    from scripts.homologar_op380_financeiro import (
        grade_differences, persist_real_grade, reconcile, report_reconciliation,
    )

    before = {"budget": "5634", "year": "30", "branch": "2", "rows": [
        ["5089", "Evento alvo", *([""] * 12), "5089"],
        ["5091", "Outro evento", *([""] * 12), "5091"],
    ]}
    proposed = deepcopy(before)
    proposed["rows"][0][2] = "0,01"
    snapshot = {"before": before, "expected": proposed}
    observed = expected_after_save(before, proposed)
    observed["rows"][0][2:14] = [",01", *([",00"] * 11)]
    observed["rows"][1][2:14] = [",01", *([",00"] * 11)]
    observed["rows"].reverse()
    totals = ["0,02", *(["0,00"] * 11)]

    differences = grade_differences(before, expected_after_save(before, proposed), observed, totals)
    assert len(differences) == 12
    assert {item[0:2] for item in differences} == {("5091", "5091")}
    report_reconciliation(snapshot, observed, totals)
    output = capsys.readouterr().out
    assert output.count("evento=5091 SEQ=5091") == 12
    assert "mês=JAN anterior='' esperado='' retornado=',01'" in output
    assert reconcile(lambda: (observed, totals), snapshot) == "ALVO_CONFERE_GRADE_DIVERGENTE"

    monkeypatch.setattr(windows_credentials, "protect_token", lambda value: "DPAPI:" + value)
    evidence = persist_real_grade(tmp_path, observed, totals)
    assert evidence.name.startswith("op380-cwb-2030-5089-jan-grade-real-")
    assert evidence.read_text(encoding="ascii").startswith("DPAPI:")


def test_manual_intervention_audit_accepts_only_attested_event(tmp_path, monkeypatch):
    import base64
    import json
    from modules.local_agent import windows_credentials
    from scripts import homologar_op380_financeiro as financial

    monkeypatch.setattr(windows_credentials, "default_config_path", lambda: tmp_path / "config.json")
    protect = lambda value: base64.b64encode(value.encode("utf-8")).decode("ascii")
    unprotect = lambda value: base64.b64decode(value).decode("utf-8")
    monkeypatch.setattr(windows_credentials, "protect_token", protect)
    monkeypatch.setattr(windows_credentials, "unprotect_token", unprotect)
    before = {"budget": "5634", "year": "30", "branch": "2", "rows": [
        ["5089", "Alvo", *([""] * 12), "5089"],
        ["5091", "Manual", *([""] * 12), "5091"],
    ]}
    expected = deepcopy(before)
    expected["rows"][0][2] = "0,01"
    journal = tmp_path / financial.JOURNAL
    journal.write_text(protect(json.dumps({"before": before, "expected": expected})), encoding="ascii")
    original = journal.read_bytes()
    observed = deepcopy(expected)
    for row in observed["rows"]:
        row[2:14] = [",01", *([",00"] * 11)]
    evidence = tmp_path / "op380-cwb-2030-5089-jan-grade-real-fixture.json.dpapi"
    evidence.write_text(protect(json.dumps({"grid": observed, "totals": ["0,02", *(["0,00"] * 11)]})),
                        encoding="ascii")
    audit = financial.reconcile_manual_intervention(evidence)
    record = json.loads(unprotect(audit.read_text(encoding="ascii")))
    assert record["remaining_differences"] == 0
    assert record["manual_event"] == "5091"
    assert journal.read_bytes() == original
    observed["rows"][0][3] = "1,00"
    evidence.write_text(protect(json.dumps({"grid": observed, "totals": ["0,02", *(["0,00"] * 11)]})),
                        encoding="ascii")
    with pytest.raises(financial.ControlledStop):
        financial.reconcile_manual_intervention(evidence)


def test_controlled_preview_later_page_recalculates_total_and_rejects_payload_drift():
    from operations.op380 import verify_financial_payload

    before = grid()
    before["rows"] += [[str(8000+i), "Evento", *([""] * 12), str(9000+i)] for i in range(100)]
    before["rows"][-1][2] = "1.234.567,89"
    totals = ["1.234.577,89", *(["0,00"] * 11)]
    snapshot, payload = controlled_preview(before, "8099", "JAN", "0.01", "1", initial_totals=totals)
    assert b"tot_jan=1234577%2C90" in payload
    assert b"&=1.234.567%2C90&seq_orcamento" in payload
    assert b"&=10%2C00" not in payload
    with pytest.raises(ValueError, match="Total mensal"):
        verify_financial_payload(snapshot["expected"], payload.replace(b"tot_jan=1234577%2C90", b"tot_jan=0%2C00"), 1)
    with pytest.raises(ValueError, match="Campos renderizados"):
        verify_financial_payload(snapshot["expected"], payload.replace(b"&=1.234.567%2C90", b"&=0%2C00"), 1)


@pytest.mark.parametrize("scenario,result,attempts", [
    ("sem_autorizacao", None, 0), ("mudanca_concorrente", None, 0), ("orcamento_trocado", None, 0),
    ("tentativa_anterior", None, 0), ("ano_errado", None, 0), ("sem_grade", None, 0),
    ("confirmada", "CONFIRMADA", 1), ("timeout_apos_gravacao", "CONFIRMADA", 1),
    ("nao_confirmada", "NAO_CONFIRMADA", 1), ("divergente", "ALVO_CONFERE_GRADE_DIVERGENTE", 1),
    ("sem_reconsulta", "CONFERIR", 1),
])
def test_financial_cli_scope_confirmation_reservation_and_single_send(tmp_path, monkeypatch, scenario, result, attempts):
    from modules.local_agent import windows_credentials
    from operations.op380 import amount
    from scripts.homologar_op380_financeiro import ControlledStop, execute

    monkeypatch.setattr(windows_credentials, "protect_token", lambda _: "synthetic-dpapi")
    initial = {"budget": "8001", "year": "30", "branch": "4",
               "rows": [["5089", "Evento", *([""] * 12), "9132"],
                        ["5000", "Outro", "1.234.567,89", *([""] * 11), "5001"]]}
    current = deepcopy(initial)
    journal = tmp_path / "test.dpapi"
    sent = []
    if scenario == "tentativa_anterior":
        journal.write_text("existing", encoding="ascii")

    def read():
        if scenario == "sem_grade":
            raise ValueError
        if sent and scenario == "sem_reconsulta":
            raise TimeoutError
        return deepcopy(current), [str(sum(amount(row[i]) for row in current["rows"])).replace(".", ",")
                                   for i in range(2, 14)]

    def confirm(prompt):
        assert "CWB 2030 5089 JAN" in prompt
        if scenario == "mudanca_concorrente":
            current["rows"][1][2] = "1.234.568,89"
        if scenario == "orcamento_trocado":
            current["budget"] = "8002"
        return "" if scenario == "sem_autorizacao" else prompt.split("digite ", 1)[1].splitlines()[0]

    def send(payload):
        assert journal.read_text(encoding="ascii") == "synthetic-dpapi"
        assert b"act=SRENV|9132@0%2C01" in payload
        assert b"seq_orcamento=8001&ano=30&cod_fil_pgto=4" in payload
        assert b"tot_jan=1234567%2C90" in payload
        sent.append(payload)
        if scenario in {"confirmada", "timeout_apos_gravacao", "divergente"}:
            current["rows"][0][2:14] = ["0,01", *(["0,00"] * 11)]
        if scenario == "divergente":
            current["rows"][1][3] = "0,00"
        if scenario == "timeout_apos_gravacao":
            raise TimeoutError

    if scenario == "ano_errado":
        current["year"] = "27"
    if result is None:
        with pytest.raises(ControlledStop):
            execute(read, send, journal, confirm=confirm)
    else:
        assert execute(read, send, journal, confirm=confirm) == result
        with pytest.raises(ControlledStop):
            execute(read, send, journal, confirm=confirm)
    assert len(sent) == attempts


def test_financial_cli_accepts_previous_pairing_without_identity():
    from scripts.homologar_op380_financeiro import ControlledStop, operator_identity

    assert operator_identity({}, identify=lambda _: "teste.user") == ("ROD", "teste.user")
    assert operator_identity({"identity": "rod/teste.user"}, identify=lambda _: pytest.fail("Pergunta indevida")) == (
        "rod", "teste.user",
    )
    with pytest.raises(ControlledStop):
        operator_identity({"identity": "outra/teste.user"})


@pytest.mark.skipif(os.name != "nt", reason="O modo financeiro usa o perfil Windows.")
def test_live_verification_reconciles_legacy_record_and_only_reads_2030(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock
    from modules.local_agent import windows_credentials
    from operations.op380 import amount
    from scripts import capturar_op380, homologar_op380_financeiro as financial
    from ssw import browser_transport, client as ssw_client
    import json

    config = tmp_path / "config.json"
    previous = config.with_name(financial.PREVIOUS_JOURNAL)
    before = {"budget": "5601", "year": "27", "branch": "2",
              "rows": [["5089", "Evento", *([""] * 12), "5089"],
                       ["5000", "Outro", *([""] * 12), "5000"]]}
    expected = deepcopy(before)
    expected["rows"][0][2] = "0,01"
    previous.write_text(json.dumps({"before": before, "expected": expected}), encoding="ascii")
    original = previous.read_bytes()
    observed = deepcopy(expected)
    observed["rows"][0][3:14] = ["0,00"] * 11
    observed["rows"][1][3] = "12,00"
    current = deepcopy(before)
    current.update(budget="8001", year="30", branch="4")
    current["rows"][0][14] = "9132"
    mocked = Mock(authenticated_unit="CWB")
    monkeypatch.setattr(windows_credentials, "default_config_path", lambda: config)
    monkeypatch.setattr(windows_credentials, "load_config", lambda _: {"identity": "rod/operador"})
    monkeypatch.setattr(windows_credentials, "unprotect_token", lambda value: value)
    monkeypatch.setattr(capturar_op380, "proxy_config", lambda: None)
    monkeypatch.setattr(browser_transport, "_individual_proxy_provider", None)
    monkeypatch.setattr(ssw_client, "SSWClient", Mock(return_value=mocked))
    readings = []

    def read(client, unit, year, **options):
        assert client is mocked and unit == "CWB"
        assert options == {"include_totals": True, "without_replica": True}
        readings.append(year)
        data = {2027: observed, 2030: current}[year]
        return data, [str(sum(amount(row[index]) for row in data["rows"])).replace(".", ",")
                      for index in range(2, 14)]

    monkeypatch.setattr(financial, "consult", read)
    financial.run_financial("verificar")
    output = capsys.readouterr().out
    assert "ALVO_CONFERE_GRADE_DIVERGENTE" in output and "orçamento 8001" in output and "SEQ 9132" in output
    assert readings == [2027, 2030]
    assert previous.read_bytes() == original and not config.with_name(financial.JOURNAL).exists()
    mocked.session.post.assert_not_called()


def prepared(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    runs = BudgetRuns(repo)
    file_hash, units = import_workbook(workbook(), 2027)
    run = runs.create("rod/operador", "ROD", 2027, file_hash, {"CWB": units["CWB"]})
    runs.queue(run, "CWB", "rod/operador", "agent", lambda year, key: "job")
    runs.sync(runs.get(run, "rod/operador"),
              lambda unit: {"status": "SUCCEEDED", "result": {"op380_grid": grid()}})
    step = runs.get(run, "rod/operador")["units"][0]
    with pytest.raises(ValueError):
        runs.authorize(run, "CWB", "rod/operador", "outra")
    runs.authorize(run, "CWB", "rod/operador", step["preview"])
    return repo, run


@pytest.mark.parametrize("scenario,status", [
    ("timeout", "CONFIRMADA"), ("concorrencia", "SIMULACAO_EXPIRADA"),
    ("divergente", "DIVERGENTE"), ("inalterado", "NAO_CONFIRMADA"), ("rede", "CONFERIR"),
])
def test_persistent_safety_with_simulated_write(tmp_path, scenario, status):
    repo, run = prepared(tmp_path)
    runs = BudgetRuns(LocalAgentRepository(repo.database_path))
    actual = grid()
    if scenario == "concorrencia":
        actual["rows"][0][2] = "2,00"
    writes = []
    def read():
        if writes and scenario == "rede":
            raise TimeoutError
        return deepcopy(actual)
    def write(expected):
        nonlocal actual
        writes.append(expected)
        if scenario not in {"inalterado", "rede"}:
            actual = deepcopy(expected)
        if scenario == "timeout":
            raise TimeoutError
        if scenario == "divergente":
            actual["rows"][1][2] = "1,00"
    assert runs.apply_offline(run, "CWB", "rod/operador", read, write) == status
    assert len(writes) == (scenario != "concorrencia")
    assert BudgetRuns(repo).get(run, "rod/operador")["units"][0]["state"] == status
    with pytest.raises(ValueError):
        runs.apply_offline(run, "CWB", "rod/operador", read, write)
    with pytest.raises(LookupError):
        runs.get(run, "rod/outro")


def test_agent_contract_and_web_csrf(tmp_path, monkeypatch):
    identity = dict(dominio="ROD", usuario="operador", unidade="CWB", session_binding="z" * 32)
    assert validate_ssw_payload(TASK, {**identity, "unidade_relatorio": "CWB", "ano": "2027"})["ano"] == "2027"
    with pytest.raises(ValueError):
        validate_ssw_payload(TASK, {**identity, "unidade_relatorio": "CWB", "ano": "2027", "act": "SRENV"})
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="example")
    app.include_router(op380.router)
    _, run = prepared(tmp_path)
    runs = BudgetRuns(LocalAgentRepository(tmp_path / "agent.db"))
    monkeypatch.setattr(op380, "access", lambda req: (None, "rod/operador", runs))
    with TestClient(app) as client:
        page = client.get(f"/op380/{run}")
        assert page.status_code == 200
        assert "11.01" in page.text and "autorização separada" in page.text
        assert client.post(f"/op380/{run}/autorizar", data={"csrf": "falso", "unit": "CWB",
                                                          "preview": "x"}).status_code == 403
        assert client.get(f"/op380/{run}/auditoria.csv").status_code == 200
        assert client.post(f"/op380/{run}/gravar", data={}).status_code == 422


def test_financial_write_is_distinct_and_persistent(tmp_path):
    repo, run = prepared(tmp_path)
    runs = BudgetRuns(repo)
    step = runs.get(run, "rod/operador")["units"][0]
    jobs = []
    def enqueue(payload, key):
        jobs.append((payload, key))
        return "write-job"
    with pytest.raises(ValueError, match="agente"):
        runs.queue_write(run, "CWB", "rod/operador", "other", step["preview"], enqueue)
    assert runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"], enqueue) == "write-job"
    assert len(jobs) == 1 and jobs[0][0]["expected"] == step["snapshot"]["expected"]
    restarted = BudgetRuns(LocalAgentRepository(repo.database_path))
    assert restarted.get(run, "rod/operador")["units"][0]["state"] == "AGUARDANDO_GRAVACAO"
    assert restarted.queue_write(run, "CWB", "rod/operador", "agent", step["preview"], enqueue) == "write-job"
    assert len(jobs) == 1
    actual = expected_after_save(step["snapshot"]["before"], step["snapshot"]["expected"])
    runs.sync_writes(runs.get(run, "rod/operador"),
                     lambda _: {"status": "SUCCEEDED", "result": {"op380_write_state": "CONFIRMADA", "op380_grid": actual}})
    assert runs.get(run, "rod/operador")["units"][0]["state"] == "CONFIRMADA"
    with pytest.raises(ValueError, match="prévia íntegra"):
        runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"], enqueue)


def test_financial_route_requires_separate_phrase_and_csrf(tmp_path, monkeypatch):
    repo, run = prepared(tmp_path)
    runs = BudgetRuns(repo)
    step = runs.get(run, "rod/operador")["units"][0]
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="example")
    app.include_router(op380.router)
    @app.get("/fixture-session")
    def fixture_session(request: Request):
        request.session["op380_csrf"] = "safe"
        return {"ok": True}
    fake = SimpleNamespace(agent_id="agent", session_binding="z" * 32,
                           identity_payload=lambda: dict(dominio="ROD", usuario="operador",
                                                         unidade="CWB", session_binding="z" * 32))
    monkeypatch.setattr(op380, "access", lambda request, scope=TASK: (fake, "rod/operador", runs))
    monkeypatch.setattr(op380, "enqueue_ssw_task", lambda *args, **kwargs: "job-write")
    with TestClient(app) as client:
        client.get("/fixture-session")
        fields = dict(csrf="safe", unit="CWB", preview=step["preview"])
        assert client.post(f"/op380/{run}/gravar", data={**fields, "confirmacao": "GRAVAR CWB",
                                                       "csrf": "bad"}).status_code == 403
        assert client.post(f"/op380/{run}/gravar", data={**fields,
                                                       "confirmacao": "CONFIRMAR CWB"}).status_code == 422
        assert runs.get(run, "rod/operador")["units"][0]["state"] == "AUTORIZADA"
        assert client.post(f"/op380/{run}/gravar", data={**fields,
                                                       "confirmacao": "GRAVAR CWB"},
                           follow_redirects=False).status_code == 303
        assert runs.get(run, "rod/operador")["units"][0]["state"] == "AGUARDANDO_GRAVACAO"


def test_confirmed_financial_cells_cannot_be_imported_twice(tmp_path):
    repo, first = prepared(tmp_path)
    runs = BudgetRuns(repo)
    step = runs.get(first, "rod/operador")["units"][0]
    runs.queue_write(first, "CWB", "rod/operador", "agent", step["preview"],
                     lambda payload, key: "write-job")
    observed = expected_after_save(step["snapshot"]["before"], step["snapshot"]["expected"])
    runs.sync_writes(runs.get(first, "rod/operador"),
                     lambda _: {"status": "SUCCEEDED", "result": {"op380_write_state": "CONFIRMADA",
                                                               "op380_grid": observed}})
    file_hash, units = import_workbook(workbook(2.00), 2027)
    second = runs.create("rod/outro", "ROD", 2027, file_hash, {"CWB": units["CWB"]})
    runs.queue(second, "CWB", "rod/outro", "agent", lambda year, key: "read-job")
    runs.sync(runs.get(second, "rod/outro"),
              lambda _: {"status": "SUCCEEDED", "result": {"op380_grid": grid()}})
    other = runs.get(second, "rod/outro")["units"][0]
    runs.authorize(second, "CWB", "rod/outro", other["preview"])
    with pytest.raises(ValueError, match="sobreposto"):
        runs.queue_write(second, "CWB", "rod/outro", "agent", other["preview"],
                         lambda payload, key: pytest.fail("Duplicate enqueued"))


def test_financial_write_reconsults_and_sends_at_most_once(monkeypatch):
    from unittest.mock import Mock
    from operations import op380 as protocol
    before = grid()
    snapshot = simulation({"5701": ["Evento", "1.01", *(["0.00"] * 11)]}, before)
    expected = snapshot["expected"]
    totals = [str(sum(protocol.amount(row[i]) for row in before["rows"])).replace(".", ",") for i in range(2, 14)]
    response = Mock(status_code=200)
    client = Mock(base_url="https://example.invalid", timeout=20)
    client.session.post.return_value = response
    reads = iter([(before, totals), (expected_after_save(before, expected),
                                     ["11,01", *totals[1:]])])
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: next(reads))
    result = protocol.write_unit_once(client, "CWB", 2027, before, expected)
    assert result["op380_write_state"] == "CONFIRMADA"
    assert result["op380_post_attempted"] is True and result["op380_http_status"] == 200
    assert len(result["op380_payload_sha256"]) == 64
    assert client.session.post.call_count == 1
    client.session.post.reset_mock()
    changed = deepcopy(before)
    changed["rows"][0][2] = "20,00"
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: (changed, totals))
    expired = protocol.write_unit_once(client, "CWB", 2027, before, expected)
    assert expired["op380_write_state"] == "SIMULACAO_EXPIRADA" and not expired["op380_post_attempted"]
    client.session.post.assert_not_called()

    client.session.post.side_effect = TimeoutError("resposta perdida")
    reads = iter([(before, totals), (expected_after_save(before, expected), ["11,01", *totals[1:]])])
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: next(reads))
    assert protocol.write_unit_once(client, "CWB", 2027, before, expected)["op380_write_state"] == "CONFIRMADA"
    assert client.session.post.call_count == 1


def test_financial_payload_rejects_arbitrary_form_and_reductions():
    identity = dict(dominio="ROD", usuario="operador", unidade="CWB", session_binding="z" * 32)
    before = grid()
    expected = simulation({"5701": ["Evento", "1.01", *(["0.00"] * 11)]}, before)["expected"]
    payload = {**identity, "unidade_relatorio": "CWB", "ano": "2027", "run": "a" * 32,
               "preview": "b" * 64, "before": before, "expected": expected}
    assert validate_ssw_payload(OP380_WRITE, payload)["run"] == "a" * 32
    with pytest.raises(ValueError):
        validate_ssw_payload(OP380_WRITE, {**payload, "act": "SRENV"})
    reduced = deepcopy(expected)
    reduced["rows"][0][2] = "9,00"
    with pytest.raises(ValueError):
        validate_ssw_payload(OP380_WRITE, {**payload, "expected": reduced})
    altered = deepcopy(expected)
    altered["rows"][1][2] = "0,00"
    with pytest.raises(ValueError):
        validate_ssw_payload(OP380_WRITE, {**payload, "expected": altered})


def test_multiple_additions_on_same_page_use_one_validated_post(monkeypatch):
    from unittest.mock import Mock
    from operations import op380 as protocol
    before = grid()
    expected = simulation({"5701": ["Evento", "1.01", "2.00", *(["0.00"] * 10)]}, before)["expected"]
    totals = [str(sum(protocol.amount(row[i]) for row in before["rows"])).replace(".", ",")
              for i in range(2, 14)]
    after = expected_after_save(before, expected)
    final_totals = [str(sum(protocol.amount(row[i]) for row in after["rows"])).replace(".", ",")
                    for i in range(2, 14)]
    readings = iter([(before, totals), (after, final_totals)])
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: next(readings))
    client = Mock(base_url="https://example.invalid", timeout=20)
    client.session.post.return_value.status_code = 200
    assert protocol.write_unit_once(client, "CWB", 2027, before, expected)["op380_write_state"] == "CONFIRMADA"
    assert client.session.post.call_count == 1


def test_dashboard_includes_unchanged_ssw_budget_and_preserves_blank_cells(tmp_path):
    repo, run = prepared(tmp_path)
    runs = BudgetRuns(repo)
    record = runs.get(run, "rod/operador")
    unit = record["units"][0]
    # Add an untouched row present only in the SSW grid.
    for key in ("before", "expected"):
        unit["snapshot"][key]["rows"].append(["9000", "Preservado", "500,37", "0,00", *([""] * 10), "9000"])
    rows = op380.dashboard(record)[0]["rows"]
    assert sum(Decimal(row["after"][0]) for row in rows if row["after"][0]) == Decimal("511.38")
    assert rows[-1]["before"][:3] == ["500.37", "0.00", None]
    assert all(value == "0.00" for value in rows[-1]["addition"])


def test_op380_batch_shares_one_lease_without_admitting_another_run(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    options = {"target_agent_id": "agent", "max_attempts": 1, "concurrency_key": "ssw.session:session"}
    first = repo.enqueue(task=TASK, payload={"unit":"CWB"}, idempotency_key="op380:run:CWB:1", **options)
    second = repo.enqueue(task=TASK, payload={"unit":"GRU"}, idempotency_key="op380:run:GRU:1", **options)
    with pytest.raises(RuntimeError, match="operação pendente"):
        repo.enqueue(task=TASK, payload={}, idempotency_key="op380:other:CWB:1", **options)
    with pytest.raises(RuntimeError, match="operação pendente"):
        repo.enqueue(task="ssw.manual.op103", payload={}, **options)
    claim = dict(agent_id="agent", capabilities={TASK}, lease_seconds=60)
    leased = repo.claim(**claim)
    assert leased["id"] == first
    assert repo.claim(**claim) is None
    repo.complete(agent_id="agent", job_id=first, lease_token=leased["lease_token"], succeeded=True)
    assert repo.claim(**claim)["id"] == second


def test_financial_units_queue_sequentially_and_exclude_other_operations(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    options = {"target_agent_id": "agent", "max_attempts": 1, "concurrency_key": "ssw.session:session"}
    first = repo.enqueue(task=OP380_WRITE, payload={}, idempotency_key="op380-write:run:CWB", **options)
    second = repo.enqueue(task=OP380_WRITE, payload={}, idempotency_key="op380-write:run:GRU", **options)
    with pytest.raises(RuntimeError, match="operação pendente"):
        repo.enqueue(task=OP380_WRITE, payload={}, idempotency_key="op380-write:other:CWB", **options)
    with pytest.raises(RuntimeError, match="operação pendente"):
        repo.enqueue(task=TASK, payload={}, idempotency_key="op380:run:MTZ:1", **options)
    claim = dict(agent_id="agent", capabilities={OP380_WRITE}, lease_seconds=60)
    leased = repo.claim(**claim)
    assert leased["id"] == first
    assert repo.claim(**claim) is None
    repo.complete(agent_id="agent", job_id=first, lease_token=leased["lease_token"], succeeded=True)
    assert repo.claim(**claim)["id"] == second


def test_interruption_preserves_budget_lock_and_other_units_can_be_resumed(tmp_path):
    repo, run = prepared(tmp_path)
    runs = BudgetRuns(repo)
    def interrupted(_expected):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        runs.apply_offline(run, "CWB", "rod/operador", grid, interrupted)
    restarted = BudgetRuns(LocalAgentRepository(repo.database_path))
    assert restarted.get(run, "rod/operador")["units"][0]["state"] == "EM_ENVIO"
    file_hash, units = import_workbook(workbook(), 2027)
    second = restarted.create("rod/outro", "ROD", 2027, file_hash, {u: units[u] for u in ("CWB", "MTZ")})
    assert restarted.overlaps(restarted.get(second, "rod/outro")) == ["CWB"]
    restarted.queue(second, "CWB", "rod/outro", "agent", lambda _year, _key: "job-cwb")
    restarted.queue(second, "MTZ", "rod/outro", "agent", lambda _year, _key: "job-mtz")
    restarted.sync(restarted.get(second, "rod/outro"),
                   lambda unit: {"status": "SUCCEEDED", "result": {"op380_grid": grid()}})
    for step in restarted.get(second, "rod/outro")["units"]:
        restarted.authorize(second, step["unit"], "rod/outro", step["preview"])
    with pytest.raises(ValueError, match="pendente de conferência"):
        restarted.apply_offline(second, "CWB", "rod/outro", grid, lambda _: pytest.fail("Duplicação"))
    actual = grid()
    def write(expected):
        actual.update(expected)
    assert restarted.apply_offline(second, "MTZ", "rod/outro", lambda: actual, write) == "CONFIRMADA"


def test_agent_dispatch_uses_bound_transport_and_only_read(monkeypatch):
    from modules.local_agent import ssw_tasks
    from operations import op380 as protocol
    from ssw import browser_transport
    from unittest.mock import Mock

    transport = Mock(observed_unit="CWB")
    acquire = Mock(return_value=transport)
    monkeypatch.setattr(browser_transport, "require_browser_session", acquire)
    read = Mock(return_value=grid())
    monkeypatch.setattr(protocol, "consult", read)
    context = Mock()
    identity = dict(dominio="ROD", usuario="operador", unidade="CWB", session_binding="y" * 32)
    result = ssw_tasks._run_manual_ssw(TASK, {**identity, "unidade_relatorio": "CWB", "ano": "2027"}, context)
    assert result == {"op380_grid": grid()}
    acquire.assert_called_once_with(domain="ROD", user="operador", session_binding="y" * 32)
    assert read.call_args.args[0].session is transport
    transport.acquire_operation.return_value.release.assert_called_once()


@pytest.mark.parametrize("domain,typed,opened,target", [
    ("BTR", "CWB", "MTZ", "GRU"),  # O formulário do Nexus sugere CWB; o SSW da BTR abre em MTZ.
    ("BTR", "MTZ", "MTZ", "MTZ"),
    ("ROD", "CWB", "CWB", "MDZ"),
])
def test_job_carries_the_unit_opened_by_ssw_and_agent_check_still_guards(
        tmp_path, monkeypatch, domain, typed, opened, target):
    from modules.local_agent import ssw_tasks
    from operations import op380 as protocol
    from ssw import browser_transport
    from ssw.browser_transport import SSWBrowserAuthenticationError
    from unittest.mock import Mock
    from web.session_store import RemoteAuthenticatedClient

    repo = LocalAgentRepository(tmp_path / "agent.db")
    monkeypatch.setattr(op380, "load_server_settings", lambda: SimpleNamespace(agent_offline_seconds=90))
    client = RemoteAuthenticatedClient(domain, "ana", typed, "z" * 48, "agent-1")
    other = RemoteAuthenticatedClient(domain, "ana", typed, "w" * 48, "agent-1")
    stranger = RemoteAuthenticatedClient(domain, "ana", typed, "z" * 48, "agent-2")

    def report(state):
        for agent, sessions in (("agent-1", [{"session_binding": "z" * 48, "state": state,
                                              "operation": "", "observed_unit": opened}]), ("agent-2", [])):
            repo.claim(agent_id=agent, capabilities={TASK}, lease_seconds=60, sessions=sessions)

    assert op380.session_identity(client, repo) == client.identity_payload()  # Agente ainda não reportou.
    report("authenticated")
    identity = op380.session_identity(client, repo)
    assert identity == {**client.identity_payload(), "unidade": opened}
    # Outro vínculo ou outro agente nunca herda a unidade desta sessão.
    assert op380.session_identity(other, repo)["unidade"] == typed
    assert op380.session_identity(stranger, repo)["unidade"] == typed

    transport = Mock(observed_unit=opened)
    acquire = Mock(return_value=transport)
    read = Mock(return_value=grid())
    monkeypatch.setattr(browser_transport, "require_browser_session", acquire)
    monkeypatch.setattr(protocol, "consult", read)
    payload = {**identity, "unidade_relatorio": target, "ano": "2027"}
    assert ssw_tasks._run_manual_ssw(TASK, payload, Mock()) == {"op380_grid": grid()}
    acquire.assert_called_once_with(domain=domain, user="ana", session_binding="z" * 48)
    assert read.call_args.args[1:] == (target, 2027)
    # A conferência do agente segue ativa: unidade divergente é recusada sem tocar no SSW.
    transport.observed_unit = "XYZ"
    with pytest.raises(SSWBrowserAuthenticationError):
        ssw_tasks._run_manual_ssw(TASK, payload, Mock())
    assert read.call_count == 1 and not transport.request.called
    report("reauthentication_required")
    assert op380.session_identity(client, repo) == client.identity_payload()


def test_query_and_write_dispatch_use_the_opened_unit(monkeypatch):
    from unittest.mock import Mock

    sent = []
    monkeypatch.setattr(op380, "load_server_settings", lambda: SimpleNamespace(
        agent_offline_seconds=90, max_payload_bytes=1, max_result_bytes=1))
    monkeypatch.setattr(op380, "enqueue_ssw_task", lambda task, payload, **kwargs: sent.append((task, payload)) or "job")
    identity = dict(dominio="BTR", usuario="ana", unidade="CWB", session_binding="z" * 48)
    client = SimpleNamespace(agent_id="a", session_binding="z" * 48, identity_payload=lambda: dict(identity))
    runs = Mock()
    runs.repo.session_status.return_value = {"state": "authenticated", "observed_unit": "MTZ"}
    runs.queue.side_effect = lambda run, code, owner, agent, enqueue: enqueue(2027, "k")
    runs.queue_write.side_effect = lambda run, unit, owner, agent, preview, enqueue, **limits: enqueue(
        {"unidade_relatorio": unit}, "w")
    record = {"id": "r", "units": [{"unit": "GRU", "state": "IMPORTADA", "job": None}]}
    assert op380.queue_units(client, "btr/ana", runs, record) == {}
    monkeypatch.setattr(op380, "access", lambda request, scope=TASK: (client, "btr/ana", runs))
    monkeypatch.setattr(op380, "validate_csrf", lambda *args: None)
    request = SimpleNamespace(state=SimpleNamespace(op380_agent_version="0.2.24"))
    op380.authorize_write(request, "r", "c", "GRU", "p", "GRAVAR GRU")
    assert [task for task, _ in sent] == [OP380_TASK, OP380_WRITE]
    assert all((item["dominio"], item["unidade"], item["unidade_relatorio"]) == ("BTR", "MTZ", "GRU")
               for _, item in sent)


def long_grid(count=150):
    rows = [[str(7000 + i), f"Evento {i}", ",00" if i % 3 == 0 else "", *([""] * 11), str(7000 + i)]
            for i in range(count)]
    rows[1][2:14] = ["1234,56", *([",00"] * 11)]
    return {"budget": "44", "branch": "2", "year": "27", "rows": rows}


def totals_of(data):
    return [format(sum(Decimal(protocol_amount(row[i])) for row in data["rows"]), ".2f").replace(".", ",")
            for i in range(2, 14)]


def protocol_amount(value):
    from operations.op380 import amount
    return amount(value)


def test_multi_page_additions_are_one_post_with_full_grid_and_last_page_inputs(monkeypatch):
    from unittest.mock import Mock
    from urllib.parse import parse_qsl
    from operations import op380 as protocol
    before = long_grid()
    records = {"7001": ["Evento 1", "1000.00", *(["0.00"] * 11)],
               "7120": ["Evento 120", "0.00", "2.50", *(["0.00"] * 10)],
               "7149": ["Evento 149", *(["0.01"] * 12)]}
    preview = simulation(records, before)
    assert not preview["errors"]
    expected = preview["expected"]
    after = expected_after_save(before, expected)
    readings = iter([(before, totals_of(before)), (after, totals_of(after))])
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: next(readings))
    client = Mock(base_url="https://example.invalid", timeout=20)
    client.session.post.return_value.status_code = 200
    result = protocol.write_unit_once(client, "CWB", 2027, before, expected)
    assert result["op380_write_state"] == "CONFIRMADA"
    assert result["op380_pages"] == [1, 2] and result["op380_rendered_page"] == 2
    assert client.session.post.call_count == 1
    body = client.session.post.call_args.kwargs["data"]
    fields = parse_qsl(body.decode("ascii"), keep_blank_values=True)
    sent = {line.split("@")[0]: line.split("@")[1:] for line in fields[0][1].split("|")[1:]}
    assert len(sent) == 150
    assert sent["7001"][0] == "2.234,56" and sent["7001"][1:] == [",00"] * 11  # inalteradas: texto do SSW
    assert sent["7120"][:2] == [",00", "2,50"] and sent["7149"] == ["0,01"] * 12
    assert sent["7000"][0] == ",00" and sent["7002"] == [""] * 12
    totals = dict(fields[1:13])
    assert totals["tot_jan"] == "2234,57" and totals["tot_fev"] == "2,51"
    assert totals["tot_mar"] == "0,01"
    anonymous = [value for name, value in fields[13:-4]]
    # Página 2 (linhas 100-149): só células preenchidas, na ordem renderizada.
    assert anonymous == ["0,00"] * 6 + ["0,00", "2,50"] + ["0,00"] * 9 + ["0,01"] * 12
    # O mesmo pacote sem a última página falha a conferência independente do act.
    with pytest.raises(ValueError):
        protocol.verify_financial_payload(after, body, 0)


def test_multi_page_divergence_is_never_masked(monkeypatch):
    from unittest.mock import Mock
    from operations import op380 as protocol
    before = long_grid()
    expected = simulation({"7001": ["Evento 1", "1.00", *(["0.00"] * 11)],
                           "7120": ["Evento 120", "1.00", *(["0.00"] * 11)]}, before)["expected"]
    partial = expected_after_save(before, expected)
    partial["rows"][120] = before["rows"][120].copy()  # SSW gravou só a primeira página
    readings = iter([(before, totals_of(before)), (partial, totals_of(partial))])
    monkeypatch.setattr(protocol, "consult", lambda *args, **kwargs: next(readings))
    client = Mock(base_url="https://example.invalid", timeout=20)
    client.session.post.return_value.status_code = 200
    assert protocol.write_unit_once(client, "CWB", 2027, before, expected)["op380_write_state"] == "DIVERGENTE"
    assert client.session.post.call_count == 1


def test_prepare_write_rejects_reductions_identity_and_description_drift():
    from operations.op380 import prepare_write
    before = long_grid()
    expected = simulation({"7001": ["Evento 1", "1.00", *(["0.00"] * 11)]}, before)["expected"]
    totals = totals_of(before)
    for mutate in (lambda g: g["rows"][1].__setitem__(2, "1,00"),
                   lambda g: g["rows"][5].__setitem__(1, "Outro"),
                   lambda g: g.__setitem__("budget", "45")):
        changed = deepcopy(expected)
        mutate(changed)
        with pytest.raises(ValueError):
            prepare_write(before, changed, totals, "1")
    with pytest.raises(ValueError):
        prepare_write(before, deepcopy(before), totals, "1")


def multi_page_run(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    runs = BudgetRuns(repo)
    records = {"7001": ["Evento 1", "1.00", *(["0.00"] * 11)], "7120": ["Evento 120", "1.00", *(["0.00"] * 11)]}
    run = runs.create("rod/operador", "ROD", 2027, "f" * 64, {"CWB": {"records": records, "errors": []}})
    runs.queue(run, "CWB", "rod/operador", "agent", lambda year, key: "job")
    runs.sync(runs.get(run, "rod/operador"),
              lambda unit: {"status": "SUCCEEDED", "result": {"op380_grid": long_grid()}})
    step = runs.get(run, "rod/operador")["units"][0]
    runs.authorize(run, "CWB", "rod/operador", step["preview"])
    return repo, runs, run, step


def test_multi_page_preview_queues_single_write_job(tmp_path):
    repo, runs, run, step = multi_page_run(tmp_path)
    jobs = []
    assert runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"],
                            lambda payload, key: jobs.append((payload, key)) or "write-job",
                            max_payload_bytes=65536, max_result_bytes=65536) == "write-job"
    assert len(jobs) == 1 and jobs[0][1] == f"op380-write:{run}:CWB"
    assert runs.get(run, "rod/operador")["units"][0]["state"] == "AGUARDANDO_GRAVACAO"


def test_undersized_queue_limits_fail_before_reservation(tmp_path):
    repo, runs, run, step = multi_page_run(tmp_path)
    for limits in ({"max_payload_bytes": 4096}, {"max_result_bytes": 4096}):
        with pytest.raises(ValueError, match="insuficiente"):
            runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"],
                             lambda payload, key: pytest.fail("Enfileirado acima do limite"), **limits)
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM op380_reservations").fetchone()[0] == 0
    assert runs.get(run, "rod/operador")["units"][0]["state"] == "AUTORIZADA"
    assert runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"], lambda payload, key: "job",
                            max_payload_bytes=65536, max_result_bytes=65536) == "job"


def test_write_payload_has_own_size_ceiling():
    from modules.local_agent.config import OP380_WRITE_MAX_PAYLOAD_BYTES
    identity = dict(dominio="ROD", usuario="operador", unidade="CWB", session_binding="z" * 32)
    rows = [[str(10000 + i), "D" * 240, *(["999999999,99"] * 12), str(10000 + i)] for i in range(2000)]
    before = {"budget": "44", "branch": "2", "year": "27", "rows": rows}
    expected = deepcopy(before)
    expected["rows"][0][2] = "1000000000,00"
    payload = {**identity, "unidade_relatorio": "CWB", "ano": "2027", "run": "a" * 32,
               "preview": "b" * 64, "before": before, "expected": expected}
    assert OP380_WRITE_MAX_PAYLOAD_BYTES == 512 * 1024
    with pytest.raises(ValueError, match="limite próprio"):
        validate_ssw_payload(OP380_WRITE, payload)


def test_only_selected_year_tab_feeds_each_unit():
    book = Workbook()
    book.remove(book.active)
    for year, value in ((2026, 99), (2027, 1.5), (2028, 77)):
        sheet = book.create_sheet(f"CWB Orç {year}")
        sheet.append([None] * 9 + ["CWB"])
        sheet.append(["EVENTO", "DESCRIÇÃO DO EVENTO", *[f"{m}/{year % 100} PREV." for m in MONTHS]])
        sheet.append([5701, "Evento", value, *([0] * 11)])
    out = BytesIO()
    book.save(out)
    _, units = import_workbook(out.getvalue(), 2027)
    assert list(units) == ["CWB"] and units["CWB"]["records"]["5701"][1] == "1.50"
    with pytest.raises(ValueError, match="Nenhuma aba"):
        import_workbook(out.getvalue(), 2029)


def test_partially_filled_edited_event_is_flagged():
    before = grid()
    before["rows"][0][3] = ""
    before["rows"][0][4] = "5,00"
    result = simulation({"5701": ["Evento", "1.00", *(["0.00"] * 11)]}, before)
    assert any("meses vazios e preenchidos" in warning for warning in result["warnings"])


def test_multi_page_write_requires_agent_0221_before_reservation(tmp_path):
    repo, runs, run, step = multi_page_run(tmp_path)
    with pytest.raises(ValueError, match="0.2.21"):
        runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"],
                         lambda payload, key: pytest.fail("Enfileirado para agente antigo"), agent_version="0.2.20")
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM op380_reservations").fetchone()[0] == 0
    assert runs.queue_write(run, "CWB", "rod/operador", "agent", step["preview"], lambda payload, key: "job",
                            agent_version="0.2.21") == "job"
