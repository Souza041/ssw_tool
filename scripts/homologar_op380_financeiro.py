"""Homologação financeira local de uma única célula OP380 e validação offline do XLSX."""

import argparse
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from datetime import datetime, timezone
from copy import deepcopy

from operations.op380 import (
    FORM_PAGE_SIZE, MAX_UPLOAD, MONTHS, TASK, UNITS, amount, captured_form, checked_grid, consult, controlled_preview,
    encode_captured_form, expected_after_save, import_workbook, same_grid, simulation, verify_financial_payload,
)
from ssw.utils import dummy
from ssw.browser_transport import SSWBrowserAuthenticationError


UNIT, YEAR, EVENT, MONTH, INCREMENT = "CWB", 2030, "5089", "JAN", "0.01"
WORKBOOK_YEAR = 2027
ORIGIN = "https://tms.ssw.inf.br"
JOURNAL = "op380-cwb-2030-5089-jan.json.dpapi"
PREVIOUS_JOURNAL = "op380-cwb-2027-5089-jan.json.dpapi"


class ControlledStop(RuntimeError):
    """Interrupção com mensagem própria para exposição no terminal."""


def checked_consultation(read):
    try:
        grid, totals = read()
        checked_grid(grid)
    except (KeyError, TypeError, ValueError):
        raise ControlledStop("O SSW não confirmou uma grade válida para CWB/2030.") from None
    if grid["year"] != "30" or int(grid["budget"]) <= 0 or int(grid["branch"]) <= 0:
        raise ControlledStop("Orçamento, filial ou exercício 2030 não confirmados.")
    return grid, totals


def checked_trial(read):
    grid, totals = checked_consultation(read)
    rows = [row for row in grid["rows"] if row[0] == EVENT]
    if len(rows) != 1 or int(rows[0][14]) <= 0:
        raise ControlledStop("Evento 5089 ou seu SEQ não confirmado.")
    if rows[0][2] != "":
        raise ControlledStop("Janeiro do evento 5089 precisa estar vazio. Confira o lançamento anterior.")
    return grid, totals


def reserve(path, snapshot):
    from modules.local_agent.windows_credentials import protect_token

    protected = protect_token(json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False))
    try:
        with path.open("x", encoding="ascii") as stream:
            stream.write(protected)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise ControlledStop("Já existe tentativa registrada nesta estação. Use --conferir.") from None


def reconcile(read, snapshot):
    try:
        grid, totals = read()
    except Exception:
        return "CONFERIR"
    totals_match = len(totals) == len(MONTHS) and all(total and amount(total) == sum(
        amount(row[index + 2]) for row in grid["rows"]
    ) for index, total in enumerate(totals))
    expected = expected_after_save(snapshot["before"], snapshot["expected"])
    if totals_match and same_grid(grid, expected):
        return "CONFIRMADA"
    if totals_match and same_grid(grid, snapshot["before"]):
        return "NAO_CONFIRMADA"
    if all(grid[key] == expected[key] for key in ("budget", "year", "branch")):
        target = next((row for row in expected["rows"] if row[0] == EVENT), None)
        observed = next((row for row in grid["rows"] if row[0] == EVENT), None)
        if (target and observed and observed[14] == target[14] and observed[2]
                and amount(observed[2]) == amount(target[2])):
            return "ALVO_CONFERE_GRADE_DIVERGENTE"
    return "DIVERGENTE"


def grade_differences(before, expected, observed, totals):
    """Descreve cada diferença da reconsulta, sem depender da ordem das linhas."""
    previous = {(row[0], row[14]): row for row in checked_grid(before)["rows"]}
    wanted = {(row[0], row[14]): row for row in checked_grid(expected)["rows"]}
    found = {(row[0], row[14]): row for row in checked_grid(observed)["rows"]}
    differences = []

    def add(key, month, old, intended, actual, reason):
        differences.append((key[0], key[1], month, old, intended, actual, reason))

    for field in ("budget", "year", "branch"):
        if expected[field] != observed[field]:
            add(("GRADE", "-"), field, before[field], expected[field], observed[field], "identidade")
    for key in sorted(wanted.keys() | found.keys()):
        old, intended, actual = previous.get(key), wanted.get(key), found.get(key)
        if intended is None or actual is None:
            add(key, "LINHA", "presente" if old else "ausente",
                "presente" if intended else "ausente", "presente" if actual else "ausente",
                "evento/SEQ ausente ou adicional")
            continue
        if intended[1] != actual[1]:
            add(key, "DESCRICAO", old[1] if old else "ausente", intended[1], actual[1], "descrição")
        for index, month in enumerate(MONTHS, 2):
            wanted_value, actual_value = intended[index], actual[index]
            if ((amount(wanted_value) if wanted_value else None)
                    == (amount(actual_value) if actual_value else None)):
                continue
            add(key, month, old[index] if old else "ausente", wanted_value, actual_value,
                "vazio versus zero" if not wanted_value or not actual_value else "valor")
    for index, month in enumerate(MONTHS, 2):
        calculated = sum(amount(row[index]) for row in observed["rows"])
        reported = totals[index - 2] if index - 2 < len(totals) else "ausente"
        if not reported or amount(reported) != calculated:
            add(("TOTAL", "-"), month, "-", str(calculated), reported, "total SSW versus soma da grade")
    return differences


def persist_real_grade(folder, grid, totals):
    """Guarda a resposta efetiva em DPAPI sem sobrescrever a tentativa original."""
    from modules.local_agent.windows_credentials import protect_token

    checked_grid(grid)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"op380-cwb-2030-5089-jan-grade-real-{stamp}.json.dpapi"
    protected = protect_token(json.dumps({"captured_utc": stamp, "grid": grid, "totals": totals},
                                         ensure_ascii=False, separators=(",", ":")))
    with path.open("x", encoding="ascii") as stream:
        stream.write(protected)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def report_reconciliation(snapshot, observed, totals):
    expected = expected_after_save(snapshot["before"], snapshot["expected"])
    differences = grade_differences(snapshot["before"], expected, observed, totals)
    print(f"Comparador atual: evento/SEQ, Decimal, sem depender da ordem. Divergências: {len(differences)}.")
    for event, seq, month, old, wanted, actual, reason in differences:
        print(f"evento={event} SEQ={seq} mês={month} anterior={old!r} esperado={wanted!r} "
              f"retornado={actual!r} motivo={reason}")
    return differences


def reconcile_manual_intervention(evidence_path):
    """Audita a intervenção declarada em 5091, sem alterar o registro da tentativa."""
    from modules.local_agent.windows_credentials import default_config_path, protect_token, unprotect_token

    folder = default_config_path().parent
    journal = folder / JOURNAL
    if (evidence_path.parent.resolve() != folder.resolve()
            or not evidence_path.name.startswith("op380-cwb-2030-5089-jan-grade-real-")
            or not evidence_path.name.endswith(".json.dpapi")):
        raise ControlledStop("Selecione uma evidência DPAPI de CWB/2030 da mesma conta Windows.")
    snapshot = read_journal(journal, YEAR)
    evidence = json.loads(unprotect_token(evidence_path.read_text(encoding="ascii")))
    observed = checked_grid(evidence["grid"])
    totals = evidence["totals"]
    expected = expected_after_save(snapshot["before"], snapshot["expected"])
    differences = grade_differences(snapshot["before"], expected, observed, totals)
    if (reconcile(lambda: (observed, totals), snapshot) != "ALVO_CONFERE_GRADE_DIVERGENTE"
            or {(event, seq) for event, seq, *_ in differences} != {("5091", "5091")}
            or {month for _, _, month, *_ in differences} != set(MONTHS)):
        raise ControlledStop("A grade real contém diferenças além da intervenção manual declarada.")
    previous = next(row for row in snapshot["before"]["rows"] if row[0] == "5091")
    planned = next(row for row in expected["rows"] if row[0] == "5091")
    if previous[14] != "5091" or any(previous[2:14]) or any(planned[2:14]):
        raise ControlledStop("O evento manual não estava vazio no registro original.")
    adjusted = deepcopy(expected)
    next(row for row in adjusted["rows"] if row[0] == "5091")[2:14] = ["0,01", *(["0,00"] * 11)]
    if (not same_grid(observed, adjusted) or len(totals) != len(MONTHS)
            or any(not total or amount(total) != sum(amount(row[index + 2]) for row in observed["rows"])
                   for index, total in enumerate(totals))):
        raise ControlledStop("A intervenção manual conhecida não explica integralmente a grade real e os totais.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    audit = folder / f"op380-cwb-2030-5089-jan-reconciliacao-manual-{stamp}.json.dpapi"
    record = {
        "captured_utc": stamp,
        "source": "Intervenção manual no evento 5091 declarada pelo operador em 10/12/2026",
        "journal_sha256": sha256(journal.read_bytes()).hexdigest(),
        "evidence_file": evidence_path.name,
        "evidence_sha256": sha256(evidence_path.read_bytes()).hexdigest(),
        "manual_event": "5091", "manual_seq": "5091", "manual_month": "JAN",
        "manual_value": "0,01", "materialized_other_months": "0,00",
        "original_result": "ALVO_CONFERE_GRADE_DIVERGENTE",
        "reconciled_result": "CONFIRMADA_COM_INTERVENCAO_MANUAL_5091",
        "remaining_differences": 0,
    }
    with audit.open("x", encoding="ascii") as stream:
        stream.write(protect_token(json.dumps(record, ensure_ascii=False, separators=(",", ":"))))
        stream.flush()
        os.fsync(stream.fileno())
    print("CWB/2030: evento 5089 confirmado; intervenção manual 5091 conferida; "
          "nenhuma outra divergência na grade ou nos totais.")
    print(f"Auditoria DPAPI preservada: {audit.name}")
    return audit


def read_journal(path, year):
    from modules.local_agent.windows_credentials import unprotect_token

    snapshot = json.loads(unprotect_token(path.read_text(encoding="ascii")))
    before, expected = checked_grid(snapshot["before"]), checked_grid(snapshot["expected"])
    if any(grid["year"] != f"{year % 100:02d}" for grid in (before, expected)):
        raise ControlledStop("O exercício do registro não corresponde à conferência solicitada.")
    return snapshot


def describe_trial(grid):
    target = next(row for row in grid["rows"] if row[0] == EVENT)
    return f"{UNIT}/{YEAR} · orçamento {grid['budget']} · filial {grid['branch']} · evento {EVENT} · SEQ {target[14]}"


def execute(read, write_once, journal, *, confirm=input):
    if journal.exists():
        raise ControlledStop("Já existe tentativa registrada nesta estação. Use --conferir.")
    before, totals = checked_trial(read)
    nonce = dummy()
    expected, payload = controlled_preview(before, EVENT, MONTH, INCREMENT, nonce, initial_totals=totals)
    proof = sha256(payload).hexdigest()[:12].upper()
    phrase = f"CONFIRMO {UNIT} {YEAR} {EVENT} {MONTH} 0,01 {proof}"
    print(f"Prévia {describe_trial(before)} · JAN vazio para R$ 0,01.")
    if confirm(f"Para autorizar um único envio, digite {phrase}\n> ").strip() != phrase:
        raise ControlledStop("Confirmação explícita ausente. Nenhum envio realizado.")
    current, current_totals = checked_trial(read)
    _, current_payload = controlled_preview(current, EVENT, MONTH, INCREMENT, nonce,
                                            initial_totals=current_totals)
    if not same_grid(before, current) or current_totals != totals or current_payload != payload:
        raise ControlledStop("A grade ou os totais mudaram após a confirmação. Nenhum envio realizado.")
    reserve(journal, {"before": before, "expected": expected["expected"], "body_sha256": sha256(payload).hexdigest()})
    try:
        write_once(payload)
    except Exception as error:
        print(f"Resposta do envio não confirmada ({type(error).__name__}). Iniciando apenas a reconsulta.")
    return reconcile(read, expected)


def operator_identity(config, *, identify=input):
    identity = config.get("identity", "")
    domain, separator, user = identity.partition("/")
    if not identity:
        domain, separator = "ROD", "/"
        user = identify("Usuário SSW ROD usado no login manual (sem senha): ").strip()
    if not separator or domain.upper() != "ROD" or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", user):
        raise ControlledStop("Informe uma identidade SSW ROD válida.")
    return domain, user


def run_financial(mode):
    from modules.local_agent.windows_credentials import default_config_path, load_config
    from scripts.capturar_op380 import proxy_config
    from ssw import browser_transport
    from ssw.client import SSWClient

    if os.name != "nt":
        raise ControlledStop("A homologação usa a conta Windows pareada e DPAPI.")
    config_path = default_config_path()
    config = load_config(config_path)
    journal = config_path.with_name(JOURNAL)
    if mode == "executar" and journal.exists():
        raise ControlledStop("Use --conferir para o registro de 2030 existente.")
    if mode == "conferir":
        if not journal.is_file():
            raise ControlledStop("Nenhuma tentativa de 2030 registrada nesta estação.")
        snapshot = read_journal(journal, YEAR)
    domain, user = operator_identity(config)
    proxy = proxy_config()
    browser_transport._individual_proxy_provider = lambda: proxy
    client = SSWClient(dominio=domain, usuario=user, unidade=UNIT, auth_mode="browser")
    client.base_url = ORIGIN
    try:
        client.login()
        if client.authenticated_unit != UNIT:
            raise ControlledStop("Autentique-se na unidade CWB.")
        lease = client.acquire_operation(TASK)
        try:
            def read():
                return consult(client, UNIT, YEAR, include_totals=True, without_replica=True)

            if mode == "verificar":
                previous = config_path.with_name(PREVIOUS_JOURNAL)
                if previous.is_file():
                    old = read_journal(previous, WORKBOOK_YEAR)
                    old_state = reconcile(lambda: consult(client, UNIT, WORKBOOK_YEAR, include_totals=True,
                                                          without_replica=True), old)
                    print(f"CWB/{WORKBOOK_YEAR} · reconciliação de leitura: {old_state}. Registro preservado.")
                else:
                    print(f"CWB/{WORKBOOK_YEAR} · registro local ausente.")
                current, totals = checked_consultation(read)
                print(f"{UNIT}/{YEAR} · orçamento existente {current['budget']} · filial {current['branch']}.")
                checked_trial(lambda: (current, totals))
                controlled_preview(current, EVENT, MONTH, INCREMENT, "1", initial_totals=totals)
                print(f"{describe_trial(current)} · janeiro vazio e totais conferidos. Nenhum envio.")
                return

            def write_once(payload):
                response = client.session.post(ORIGIN + "/bin/ssw1155", data=payload,
                                               timeout=client.timeout, allow_redirects=False)
                if not 200 <= response.status_code < 300:
                    raise ControlledStop("Resposta HTTP de gravação sem confirmação.")

            if mode == "conferir":
                observed, observed_totals = read()
                evidence = persist_real_grade(config_path.parent, observed, observed_totals)
                print(f"Grade real protegida em DPAPI: {evidence.name}")
                report_reconciliation(snapshot, observed, observed_totals)
                state = reconcile(lambda: (observed, observed_totals), snapshot)
            else:
                state = execute(read, write_once, journal)
            print(f"Resultado da conferência integral: {state}.")
            if state != "CONFIRMADA":
                raise ControlledStop("Preserve o registro local e reconcilie antes de qualquer ação manual.")
        finally:
            lease.release()
    finally:
        client.close()


def _ssw_text(value):
    """Representação devolvida pelo XML do SSW: sem separador de milhar."""
    return format(value, ".2f").replace(".", ",")


def _simulated_server(before, payload):
    """Modelo do SSW para a validação offline: persiste o act e materializa linhas antes vazias."""
    from urllib.parse import parse_qsl

    action = parse_qsl(payload.decode("ascii"), keep_blank_values=True, strict_parsing=True)[0][1]
    sent = {cells[0]: cells[1:] for cells in (line.split("@") for line in action.split("|")[1:])}
    rows = []
    for row in before["rows"]:
        months = [_ssw_text(amount(value)) if value else "" for value in sent[row[14]]]
        if not any(row[2:14]) and any(months):
            months = [value or "0,00" for value in months]
        rows.append([row[0], row[1], *months, row[14]])
    grid = {**before, "rows": rows}
    return grid, [_ssw_text(sum(amount(r[i]) for r in rows)) for i in range(2, 14)]


def _json_bytes(value):
    from modules.local_agent.contracts import checked_json_object

    return len(checked_json_object(value, maximum_bytes=1 << 30, label="Medição").encode("utf-8"))


def measure_unit(code, data, before, totals):
    """Executa prévia, POST único e reconsulta sobre o SSW simulado; devolve as medições."""
    from unittest.mock import Mock
    import operations.op380 as protocol

    preview = simulation(data["records"], before)
    if preview["errors"]:
        raise ControlledStop(f"{code}: {len(preview['errors'])} divergência(s) bloqueante(s) na simulação.")
    expected = preview["expected"]
    for i, month in enumerate(MONTHS, 2):
        planned = sum(Decimal(row[i - 1]) for row in data["records"].values())
        observed = sum(amount(row[i]) for row in expected["rows"]) - sum(amount(row[i]) for row in before["rows"])
        if observed != planned:
            raise ControlledStop(f"{code}: acréscimo de {month} divergente da planilha.")
    identity = {"dominio": "ROD", "usuario": "u" * 32, "unidade": code, "session_binding": "b" * 128}
    write_payload = {**identity, "unidade_relatorio": code, "ano": str(WORKBOOK_YEAR), "run": "0" * 32,
                     "preview": "0" * 64, "before": before, "expected": expected}
    from modules.local_agent.ssw_tasks import validate_ssw_payload
    from modules.local_agent.config import OP380_WRITE
    validate_ssw_payload(OP380_WRITE, write_payload)
    posts = []
    state = {"grid": (before, totals)}

    def consult(*_args, **_kwargs):
        return deepcopy(state["grid"])

    def post(_url, *, data, **_kwargs):
        posts.append(data)
        state["grid"] = _simulated_server(before, data)
        return Mock(status_code=200)

    client = Mock(base_url=ORIGIN, timeout=60)
    client.session.post.side_effect = post
    original = protocol.consult
    protocol.consult = consult
    try:
        result = protocol.write_unit_once(client, code, WORKBOOK_YEAR, before, expected)
    finally:
        protocol.consult = original
    if result["op380_write_state"] != "CONFIRMADA" or len(posts) != 1:
        raise ControlledStop(f"{code}: o ciclo offline de gravação não confirmou a grade ({result['op380_write_state']}).")
    if not same_grid(result["op380_grid"], expected_after_save(before, expected)):
        raise ControlledStop(f"{code}: grade reconsultada diverge da prévia materializada.")
    return {
        "unit": code, "events": len(before["rows"]), "changes": len(preview["changes"]),
        "warnings": len(preview["warnings"]), "pages": result["op380_pages"],
        "read_payload": _json_bytes({**identity, "unidade_relatorio": code, "ano": str(WORKBOOK_YEAR)}),
        "read_result": _json_bytes({"op380_grid": before}),
        "write_payload": _json_bytes(write_payload),
        "write_result": _json_bytes(result),
        "post_body": len(posts[0]),
        "sha256": result["op380_payload_sha256"],
    }


def validate_workbook(workbook, capture, *, report=None):
    from scripts.validar_op380_offline import parse_historical, read_capture

    with workbook.open("rb") as stream:
        _, units = import_workbook(stream.read(MAX_UPLOAD + 1), WORKBOOK_YEAR)
    if set(units) not in ({"MDZ"}, set(UNITS) - {"MDZ"}, set(UNITS)):
        raise ControlledStop("A planilha precisa conter as seis unidades operacionais, a MDZ ou ambas.")
    if UNIT in units:
        if capture is None:
            raise ControlledStop("Informe --captura para validar a CWB com a grade histórica.")
        historical, historical_totals = parse_historical(read_capture(capture)[32])
    measures = []
    for index, code in enumerate(UNITS, 1):
        if code not in units:
            continue
        data = units[code]
        if data["errors"]:
            raise ControlledStop(f"{code}: a planilha contém {len(data['errors'])} erro(s) de importação.")
        events = list(data["records"].items())
        if code == UNIT:
            scenarios = [("histórica", historical, historical_totals)]
        else:
            sparse = {"year": "27", "budget": str(index), "branch": str(index),
                      "rows": [[event, values[0], *(["1.234.567,89"] if row == 0 else [""]), *([""] * 11),
                                str(10000 + row)] for row, (event, values) in enumerate(events)]}
            scenarios = [("sintética", sparse, None)]
        # Grade cheia para dimensionamento: todos os meses preenchidos com valores de 12 dígitos.
        full = {"year": "27", "budget": "9" * 6, "branch": "9" * 3, "rows": [
            [event, values[0], *(["999999999,99"] * 12), str(100000 + row)] for row, (event, values) in enumerate(events)]}
        scenarios.append(("cheia", full, None))
        for label, before, totals in scenarios:
            totals = totals or [_ssw_text(sum(amount(r[i]) for r in before["rows"])) for i in range(2, 14)]
            for page in range((len(before["rows"]) + FORM_PAGE_SIZE - 1) // FORM_PAGE_SIZE):
                after = simulation(data["records"], before)["expected"]
                payload = encode_captured_form(captured_form(after, "1", recalculated=MONTHS, page=page))
                verify_financial_payload(after, payload, page)
            measure = {**measure_unit(code, data, before, totals), "grid": label}
            measures.append(measure)
            print(f"{code}: grade {label}, {measure['events']} eventos, {measure['changes']} acréscimos, "
                  f"{measure['warnings']} avisos, páginas {measure['pages']} · POST único {measure['post_body']} B · "
                  f"payload {measure['write_payload']} B · resultado {measure['write_result']} B · CONFIRMADA offline")
    largest = {key: max(m[key] for m in measures) for key in ("read_payload", "read_result", "write_payload",
                                                               "write_result", "post_body")}
    print("Maiores medições (bytes): " + ", ".join(f"{key}={value}" for key, value in largest.items()))
    if report:
        report.write_text(json.dumps({"workbook_sha256": sha256(workbook.read_bytes()).hexdigest(),
                                      "measures": measures, "largest": largest}, indent=2), encoding="utf-8")
    return measures


def main():
    for key in ("DEBUG", "PWDEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE", "SSLKEYLOGFILE"):
        os.environ.pop(key, None)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--planilha", type=Path)
    mode.add_argument("--executar", action="store_true")
    mode.add_argument("--conferir", action="store_true")
    mode.add_argument("--reconciliar-intervencao-manual", type=Path)
    mode.add_argument("--verificar", action="store_true", help="Reconcilia 2027 e consulta 2030, somente leitura.")
    parser.add_argument("--captura", type=Path)
    parser.add_argument("--relatorio", type=Path, help="JSON opcional com as medições, sem valores da planilha.")
    args = parser.parse_args()
    if args.captura and not args.planilha:
        parser.error("--captura deve ser usada exclusivamente com --planilha.")
    try:
        if args.planilha:
            validate_workbook(args.planilha, args.captura, report=args.relatorio)
        elif args.reconciliar_intervencao_manual:
            reconcile_manual_intervention(args.reconciliar_intervencao_manual)
        else:
            run_financial("verificar" if args.verificar else "conferir" if args.conferir else "executar")
    except ControlledStop as error:
        parser.exit(1, f"{error}\n")
    except SSWBrowserAuthenticationError as error:
        parser.exit(1, f"Conferência interrompida: {error}\n")
    except (Exception, KeyboardInterrupt) as error:
        parser.exit(1, f"Homologação interrompida ({type(error).__name__}). Se houve tentativa, use --conferir.\n")


if __name__ == "__main__":
    main()
