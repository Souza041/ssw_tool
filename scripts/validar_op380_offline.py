"""Reproduz os POSTs históricos da OP380 somente no Chromium offline."""

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright

from modules.local_agent.windows_credentials import unprotect_token
from operations.op380 import (
    BudgetFields, MONTHS, amount, captured_form, controlled_preview, created_budget, encode_captured_form, form_totals, parse_grid,
    prepare_write, simulation,
)


ORIGIN = "http://op380.invalid"
FORM_PATH = "/bin/ssw1155"
SCRIPTS = ("lookup_251126.js", "srcore_180923.js", "ssw_020926.js", "ssw1155_310113.js")
REPLAYS = ((32, 41), (42, 51))
PAGE_SETTLE_MS = 400  # O SSW move o foco pouco depois de trocar de página; editar antes perde o valor.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'none'; form-action 'none'; object-src 'none'; frame-src 'none'; base-uri 'none'")


class OfflineValidationError(ValueError):
    """Falha com mensagem própria que não carrega valores do formulário."""


def read_capture(folder):
    wanted = {(response, "response_body") for response, _ in REPLAYS}
    wanted.update((request, "request_body") for _, request in REPLAYS)
    captured = {}
    with (folder / "corpos-privados.dpapi.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            key = record["id"], record["stage"]
            if key in wanted:
                if record["id"] in captured:
                    raise OfflineValidationError("Registro duplicado na captura.")
                captured[record["id"]] = base64.b64decode(unprotect_token(record["dpapi"]), validate=True)
    if len(captured) != len(wanted):
        raise OfflineValidationError("Captura histórica incompleta.")
    return captured


def parse_historical(body):
    html = body.decode("iso-8859-1")
    declared = BudgetFields(html, {"ano"}).values["ano"]
    return parse_grid(html, 2000 + int(declared)), form_totals(html)


def fields(body):
    return parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True)


def load_page(context, page, html, scripts):
    context.unroute("**/*")
    def route(request_route):
        request = request_route.request
        url = urlsplit(request.url)
        if request.method != "GET" or f"{url.scheme}://{url.netloc}" != ORIGIN:
            request_route.abort()
        elif url.path == FORM_PATH:
            request_route.fulfill(body=html, content_type="text/html; charset=iso-8859-1",
                                  headers={"Content-Security-Policy": CSP})
        elif url.path in scripts:
            request_route.fulfill(body=scripts[url.path], content_type="text/javascript; charset=iso-8859-1")
        else:
            request_route.abort()
    context.route("**/*", route)
    page.goto(ORIGIN + FORM_PATH, wait_until="load")
    if page.evaluate("() => !recordCount || rpp !== 100 || !document.querySelector('input.data')?.onchange"):
        raise OfflineValidationError("O formulário nativo não completou a inicialização.")


def edit(page, row, column, value):
    element = page.locator(f'input.data[row="{row}"][col="{column}"]')
    element.focus()
    element.fill(value)
    element.evaluate("input => input.blur()")


def native_body(page, nonce):
    page.clock.set_fixed_time(datetime.fromtimestamp(int(nonce) / 1000, tz=timezone.utc))
    result = page.evaluate("() => { const count = __op380Posts.length; sendXML(); "
                           "if (__op380Posts.length !== count + 1) throw Error(); return __op380Posts.at(-1); }")
    return result.encode("ascii")


def identical(actual, expected, stage):
    if actual != expected:
        raise OfflineValidationError(f"{stage}: bytes divergentes (esperado {len(expected)}, obtido {len(actual)}).")


def replay(context, page, captured, scripts):
    for response, request in REPLAYS:
        before, totals = parse_historical(captured[response])
        expected = fields(captured[request])
        _, save = expected[0]
        _, nonce = expected[-1]
        prefix, *sent_rows = [row.split("@") for row in save.split("|")]
        if prefix != ["SRENV"] or len(sent_rows) != len(before["rows"]):
            raise OfflineValidationError("A captura histórica não contém a grade completa.")
        after = {**before, "rows": [row.copy() for row in before["rows"]]}
        changes = []
        for index, (old, sent) in enumerate(zip(before["rows"], sent_rows, strict=True)):
            if len(sent) != 13 or sent[0] != old[14]:
                raise OfflineValidationError("A captura histórica tem sequência ou número de meses divergente.")
            for column, value in enumerate(sent[1:], 2):
                if value != old[column]:
                    changes.append((index, column, value))
                    after["rows"][index][column] = value
        if len(changes) != 1 or changes[0][1] != 3:
            raise OfflineValidationError("O POST histórico deveria alterar uma única célula de fevereiro.")
        load_page(context, page, captured[response], scripts)
        edit(page, *changes[0])
        # A captura mostra janeiro recalculado sem alterar o texto da célula.
        # Exercitamos a mesma função nativa sem atribuir um gesto de UI ao operador.
        page.evaluate("() => totaliza(2)")
        identical(native_body(page, nonce), captured[request], f"JS do POST {request}")
        model = captured_form(after, nonce, initial_totals=totals, recalculated=("JAN", "FEV"))
        identical(encode_captured_form(model), captured[request], f"Python do POST {request}")
        print(f"POST {request}: {len(captured[request])} bytes idênticos, {len(sent_rows)} eventos, "
              f"{sum(not name for name, _ in expected)} campos anônimos.")


def synthetic_cases(context, page, raw, scripts):
    grid, totals = parse_historical(raw)
    load_page(context, page, raw, scripts)
    # Use the historical layout with only two synthetic rows changed in the XML.
    page.evaluate("""() => {
        const rows = srxml.getElementsByTagName('r');
        for (const [index, seq] of [[0, '999001'], [100, '999002']]) {
            rows[index].childNodes[14].textContent = seq;
            for (let col = 2; col < 14; col++) rows[index].childNodes[col].textContent = '';
        }
        fillTable2(0);
        calcula();
    }""")
    for index, sequence in ((0, "999001"), (100, "999002")):
        grid["rows"][index][14] = sequence
        grid["rows"][index][2:14] = [""] * 12
    nonce = "1760000000000"
    edit(page, 0, 2, "1234,56")
    grid["rows"][0][2] = "1.234,56"
    same_page = captured_form(grid, nonce, initial_totals=totals, recalculated=("JAN",))
    identical(native_body(page, nonce), encode_captured_form(same_page), "Materialização na primeira página")
    if not page.evaluate("() => srxml.getElementsByTagName('r')[0].childNodes[2].firstChild.nodeType === Node.TEXT_NODE"):
        raise OfflineValidationError("Materialização não criou um nó de texto.")
    page.evaluate("() => movenext()")
    page.wait_for_timeout(PAGE_SETTLE_MS)
    edit(page, 100, 2, "0,00")
    grid["rows"][100][2] = "0,00"
    page_two = captured_form(grid, nonce, initial_totals=totals, recalculated=("JAN",), page=1)
    native = native_body(page, nonce)
    identical(native, encode_captured_form(page_two), "Segunda página")
    print(f"Paginação: ACT com {len(grid['rows'])} eventos nas duas páginas; parâmetros anônimos "
          f"{sum(not name for name, _ in same_page)}/{sum(not name for name, _ in page_two)}.")
    print("Célula vazia materializada, zero explícito preservado e SEQ distinto do código.")
    edit(page, 100, 2, "1,00")
    grid["rows"][100][2] = "1,00"
    native = fields(native_body(page, nonce))
    if dict(native)["tot_jan"] == format(sum(amount(row[2]) for row in grid["rows"]), ".2f").replace(".", ","):
        raise OfflineValidationError("A navegação para a segunda página reaplicou a atualização de totais.")
    print("Na segunda página, a edição altera o ACT sem atualizar o total mensal.")
    # Demonstrate the site bug with two thousands separators, without accepting its fiscal total.
    edit(page, 100, 5, "1234567,89")
    grid["rows"][100][5] = "1.234.567,89"
    page.evaluate("() => totaliza(5)")
    native_april = dict(fields(native_body(page, nonce)))["tot_abr"]
    if amount(native_april) == sum(amount(row[5]) for row in grid["rows"]):
        raise OfflineValidationError("O teste de dois separadores não reproduziu a divergência nativa.")
    repaired = dict(captured_form(grid, nonce, initial_totals=totals, recalculated=("JAN", "ABR"), page=1))
    if amount(repaired["tot_abr"]) != sum(amount(row[5]) for row in grid["rows"]):
        raise OfflineValidationError("O motor não corrigiu a divergência nativa.")
    print("Totais com múltiplos separadores: divergência nativa reproduzida e corrigida com Decimal.")


def read_diagnosis(folder, unit):
    found = []
    with (folder / "corpos-privados.dpapi.jsonl").open(encoding="ascii") as stream:
        for line in stream:
            record = json.loads(line)
            if (record["unidade"], record["etapa"]) == (unit, "grade"):
                found.append(base64.b64decode(unprotect_token(record["dpapi"]), validate=True))
    if len(found) != 1:
        raise OfflineValidationError("O diagnóstico não tem uma única grade desta unidade.")
    return found[0]


def first_write(context, page, raw, scripts, event, month, increment):
    """Compara o primeiro SRENV de um orçamento sem número com o JavaScript original."""
    grid, totals = parse_historical(raw)
    if created_budget(grid):
        raise OfflineValidationError("Este orçamento já tem número no SSW.")
    position = next((i for i, row in enumerate(grid["rows"]) if row[0] == event), None)
    if position is None:
        raise OfflineValidationError("O evento não existe na grade.")
    column, nonce = MONTHS.index(month) + 2, "1760000000000"
    increments = ["0.00"] * 12
    increments[column - 2] = increment
    preview = simulation({event: ["", *increments]}, grid)
    _, payload, layout = prepare_write(grid, preview["expected"], totals, nonce)
    load_page(context, page, raw, scripts)
    page.wait_for_timeout(400)  # O SSW posiciona o foco inicial depois da carga.
    if position >= 100:
        page.evaluate("(position) => moveto(Math.floor(position / rpp) + 1)", position)
        page.wait_for_timeout(PAGE_SETTLE_MS)
    edit(page, position, column, increment.replace(".", ","))
    page.wait_for_timeout(200)
    untouched = native_body(page, nonce)
    # Na página sem número, fl() falha antes de calcula(), e o SSW não atualiza o total mensal.
    page.evaluate("(column) => totaliza(column)", column)
    identical(native_body(page, nonce), payload, "Primeira gravação")
    different = [name for (name, a), (_, b) in zip(fields(untouched), fields(payload), strict=True) if a != b]
    print(f"Primeira gravação: {len(payload)} bytes idênticos ao JavaScript, {len(grid['rows'])} eventos, "
          f"página {layout['op380_rendered_page']}. Sem o recálculo, só difere: {different or 'nada'}.")
    print(f"SHA-256 {sha256(payload).hexdigest()}. Nenhum envio foi executado.")


def validate(args):
    scripts = {"/scripts/" + name: (args.scripts / name).read_bytes() for name in SCRIPTS}
    captured = read_diagnosis(args.diagnostico, args.unidade) if args.diagnostico else read_capture(args.captura)
    for key in ("DEBUG", "PWDEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE", "SSLKEYLOGFILE"):
        os.environ.pop(key, None)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=[
            "--no-proxy-server", "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        try:
            context = browser.new_context(service_workers="block")
            context.add_init_script("""{
                window.__op380Posts = [];
                XMLHttpRequest.prototype.open = function(method, url) {
                    this.offlineMethod = method;
                    this.offlineURL = new URL(url, location.href);
                };
                XMLHttpRequest.prototype.setRequestHeader = function() {};
                XMLHttpRequest.prototype.send = function(body) {
                    if (this.offlineMethod === 'POST' && this.offlineURL.origin === 'http://op380.invalid' &&
                        this.offlineURL.pathname === '/bin/ssw1155') window.__op380Posts.push(body);
                };
            }""")
            page = context.new_page()
            page.on("dialog", lambda dialog: dialog.dismiss())
            if args.diagnostico:
                first_write(context, page, captured, scripts, args.evento, args.mes, args.acrescimo)
                return
            replay(context, page, captured, scripts)
            synthetic_cases(context, page, captured[32], scripts)
            if args.evento:
                grid, totals = parse_historical(captured[32])
                nonce = "1760000000000"
                try:
                    snapshot, candidate = controlled_preview(grid, args.evento, args.mes, args.acrescimo, nonce,
                                                             initial_totals=totals)
                except ValueError:
                    raise OfflineValidationError(
                        "Prévia rejeitada. Confira o evento, o acréscimo e os totais da grade."
                    ) from None
                change = snapshot["changes"][0]
                row = next(index for index, row in enumerate(grid["rows"]) if row[0] == args.evento)
                load_page(context, page, captured[32], scripts)
                if row >= 100:
                    page.evaluate("(position) => moveto(Math.floor(position / rpp) + 1)", row)
                    page.wait_for_timeout(PAGE_SETTLE_MS)
                edit(page, row, MONTHS.index(args.mes) + 2, change["expected"].replace(".", ","))
                if row >= 100:
                    page.evaluate("(column) => totaliza(column)", MONTHS.index(args.mes) + 2)
                identical(native_body(page, nonce), candidate, "Acréscimo controlado")
                print(f"Prévia offline de {change['month']} conferida com o JavaScript original.")
                print(f"Corpo simulado SHA-256 {sha256(candidate).hexdigest()}. Nenhum envio foi executado.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scripts", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--captura", type=Path)
    source.add_argument("--diagnostico", type=Path, help="Pasta de diagnosticar_op380, para a primeira gravação.")
    parser.add_argument("--unidade")
    parser.add_argument("--evento")
    parser.add_argument("--mes", choices=MONTHS)
    parser.add_argument("--acrescimo")
    arguments = parser.parse_args()
    choices = (arguments.evento, arguments.mes, arguments.acrescimo)
    if any(choices) and not all(choices):
        parser.error("--evento, --mes e --acrescimo são obrigatórios em conjunto.")
    if arguments.diagnostico and not (all(choices) and arguments.unidade):
        parser.error("--diagnostico exige --unidade, --evento, --mes e --acrescimo.")
    try:
        validate(arguments)
    except OfflineValidationError as error:
        parser.exit(1, f"Validação offline interrompida: {error}\n")
    except Exception as error:
        parser.exit(1, f"Validação offline interrompida: {type(error).__name__}.\n")
