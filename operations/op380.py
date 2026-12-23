"""Importação, comparação e protocolo de leitura do orçamento SSW."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
import json
import re
import unicodedata
from urllib.parse import parse_qsl, quote_plus
from zipfile import BadZipFile, ZipFile
import xml.etree.ElementTree as ET

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from modules.local_agent.config import OP380_TASK as TASK
from ssw.utils import dummy


UNITS = ("MTZ", "CWB", "JOI", "GRU", "POA", "FRT", "MDZ")
# Prefixos aceitos nas abas. Uma aba sem domínio no nome nem no título segue o modelo original da ROD.
WORKBOOK_DOMAINS = ("ROD", "BTR")
MONTHS = "JAN FEV MAR ABR MAI JUN JUL AGO SET OUT NOV DEZ".split()
MAX_UPLOAD = 12 * 1024 * 1024
CENT = Decimal("0.01")
SSW_MONEY = re.compile(r"-?(?:[0-9]{0,12}|[0-9]{1,3}(?:\.[0-9]{3}){1,3}),[0-9]{2}\Z")
NUMBER_ID = re.compile(r"[0-9]{1,15}\Z")
WRITE_BLOCK = "A gravação exige permissão financeira e autorização separada da confirmação da prévia."
FORM_PAGE_SIZE = 100
UNCREATED_BUDGET = ("Primeira gravação: o orçamento ainda não tem número no SSW. O Nexus confere o número atribuído "
                    "e todos os valores depois do envio.")


class BudgetUnitMismatch(ValueError):
    """O portal não confirmou a unidade solicitada."""


class BudgetRejected(ValueError):
    """Resposta recusada, com o motivo exato e sem reproduzir valores do orçamento."""

    def __init__(self, reason, message, detail=""):
        super().__init__(message)
        self.reason, self.detail = reason, str(detail)[:80]


def shape(value):
    """Formato de um campo: dígitos viram 9 e letras viram A."""
    return re.sub(r"[^\W\d_]", "A", re.sub(r"\d", "9", str(value)))[:30] or "vazio"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def normalized(value):
    return " ".join(unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().upper().split())


def decimal_value(value):
    if value is None:
        return Decimal("0.00")
    if type(value) not in (int, float, Decimal, str):
        raise ValueError("Valor previsto inválido.")
    number = str(value).strip()
    if SSW_MONEY.fullmatch(number):
        number = number.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(number)
        if not amount.is_finite() or not 0 <= amount < 10**12:
            raise ValueError("Valor previsto negativo ou fora do limite.")
        rounded = amount.quantize(CENT, rounding=ROUND_HALF_UP)
        if amount and not rounded:
            raise ValueError("Valor previsto não zerado inferior à precisão de centavos.")
        return rounded
    except InvalidOperation:
        raise ValueError("Valor previsto inválido.") from None


def read_unit(sheet, cached, year, unit):
    header = None
    records, errors = {}, []
    for index, (formula_row, value_row) in enumerate(zip(sheet.iter_rows(max_col=110), cached.iter_rows(max_col=110), strict=True), 1):
        labels = [normalized(c.value) for c in value_row]
        if header is None:
            if index <= 12 and "EVENTO" in labels and "DESCRICAO DO EVENTO" in labels:
                wanted = ["EVENTO", "DESCRICAO DO EVENTO", *(f"{m}/{year % 100:02d} PREV." for m in MONTHS)]
                if any(labels.count(label) != 1 for label in wanted):
                    raise ValueError("Cabeçalhos de previsão ausentes ou duplicados.")
                header = [labels.index(label) for label in wanted]
            elif index >= 12:
                raise ValueError("Cabeçalho orçamentário ausente.")
            continue
        try:
            if any(formula_row[i].data_type == "f" and value_row[i].value is None for i in header):
                raise ValueError("Há fórmula sem valor calculado em coluna operacional.")
            if any(value_row[i].data_type == "e" for i in header):
                raise ValueError("Há erro do Excel em coluna operacional.")
            code, description, *values = (value_row[i].value for i in header)
            if code in (None, "") and description in (None, "") and all(v in (None, "") for v in values):
                continue
            code = str(code if code is not None else "").strip()
            amounts = [decimal_value(v) for v in values]
            if not NUMBER_ID.fullmatch(code) or code in records:
                raise ValueError("Evento inválido, ausente ou duplicado.")
            if not isinstance(description, str) or not description.strip() or len(description) > 240:
                raise ValueError("Descrição do evento inválida.")
            records[code] = [description.strip(), *map(str, amounts)]
        except ValueError as error:
            errors.append(f"Linha {index}: {error}")
    if header is None or not records:
        errors.append("A unidade não tem uma grade operacional válida.")
    return {"records": records, "errors": errors}


def sheet_domain(title, prefix, unit, labels):
    """Confere o nome da aba com a primeira linha e devolve o domínio da aba."""
    heading = next((label for label in labels if "ORCAMENTO" in label), "")
    named = re.findall(r"[A-Z0-9]+", heading.split("ORCAMENTO")[0])
    domains = {token for token in named if token in WORKBOOK_DOMAINS} | ({prefix} if prefix else set())
    # J1 traz a unidade ou, em abas de domínio, o filtro da filial: "<>GRU" exclui a GRU.
    branch = labels[9] if len(labels) > 9 else ""
    excluded = branch[2:].strip() if branch.startswith("<>") else ""
    if branch in WORKBOOK_DOMAINS:
        domains.add(branch)
        branch = ""
    if len(domains) > 1:
        raise ValueError(f'O domínio da aba "{title}" diverge do cabeçalho.')
    units = {token for token in named if len(token) == 3 and token not in WORKBOOK_DOMAINS}
    if excluded == unit or (branch and not excluded and branch != unit) or units - {unit}:
        raise ValueError(f'A unidade da aba "{title}" diverge do cabeçalho.')
    return domains.pop() if domains else WORKBOOK_DOMAINS[0]


def import_workbook(raw, year, domain="ROD"):
    return read_workbook(raw, year, domain)[:2]


def read_workbook(raw, year, domain="ROD"):
    """Lê as abas do domínio autenticado. Devolve hash, unidades e avisos das abas ignoradas."""
    if not raw or len(raw) > MAX_UPLOAD or not 2000 <= year <= 2099:
        raise ValueError("Envie um XLSX de até 12 MiB e um exercício válido.")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > 2000 or sum(member.file_size for member in members) > 192 * 1024 * 1024:
                raise ValueError("A planilha descompactada excede o limite permitido.")
        formulas = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            values = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
            try:
                units, ignored = {}, []
                for sheet in formulas:
                    match = re.fullmatch(r"(?:(ROD|BTR) )?([A-Z0-9]{3}) ORC ([0-9]{4})", normalized(sheet.title))
                    if not match:
                        continue
                    prefix, unit, declared = match.groups()
                    if int(declared) != year:
                        # Somente a aba do exercício selecionado alimenta a unidade.
                        continue
                    if unit in WORKBOOK_DOMAINS:
                        ignored.append(f'Aba "{sheet.title}" ignorada: consolidado de {unit}, sem unidade.')
                        continue
                    first = next(values[sheet.title].iter_rows(max_row=1, max_col=20), ())
                    owner = sheet_domain(sheet.title, prefix, unit, [normalized(cell.value) for cell in first])
                    if owner != domain:
                        ignored.append(f'Aba "{sheet.title}" ignorada: pertence a {owner}/{unit}, '
                                       f'e a sessão atual é {domain}.')
                        continue
                    if unit not in UNITS or unit in units:
                        raise ValueError("Aba operacional com unidade, exercício ou nome duplicado inválido.")
                    if (sheet.max_row or 0) > 5000 or (sheet.max_column or 0) > 256:
                        raise ValueError("Dimensão da aba operacional excede o limite.")
                    units[unit] = read_unit(sheet, values[sheet.title], year, unit)
            finally:
                values.close()
        finally:
            formulas.close()
    except (BadZipFile, KeyError, OSError, ET.ParseError, InvalidFileException, IndexError):
        raise ValueError("Não foi possível ler a estrutura XLSX.") from None
    if not units:
        raise ValueError(" ".join([f"Nenhuma aba operacional de {domain} do exercício foi encontrada.", *ignored]))
    return sha256(raw).hexdigest(), units, ignored


class BudgetFields(HTMLParser):
    def __init__(self, html, names):
        super().__init__()
        self.names, self.values = names, {}
        self.feed(html)
        if set(self.values) != names:
            raise BudgetRejected("campos_ausentes", "Campos orçamentários esperados ausentes no SSW.",
                                 ", ".join(sorted(names - set(self.values))))

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        name = fields.get("name")
        if tag == "input" and name in self.names:
            if name in self.values:
                raise BudgetRejected("campo_duplicado", "Campo orçamentário duplicado no SSW.", name)
            self.values[name] = fields.get("value", "")


def bad_cell(row):
    if not isinstance(row, list) or len(row) != 15 or not all(isinstance(value, str) for value in row):
        return "colunas"
    if len(row[1]) > 240:
        return "descrição longa"
    index = next(i for i, value in enumerate(row) if i != 1 and (
        not NUMBER_ID.fullmatch(value) if i in (0, 14) else value and not SSW_MONEY.fullmatch(value)))
    return f"{'evento' if index == 0 else 'SEQ' if index == 14 else MONTHS[index - 2]}: {shape(row[index])}"


def checked_grid(grid):
    if not isinstance(grid, dict) or set(grid) != {"budget", "year", "branch", "rows"}:
        raise ValueError("Grade OP380 inválida.")
    for key, label in (("budget", "orçamento"), ("year", "exercício"), ("branch", "filial")):
        if not isinstance(grid[key], str) or not NUMBER_ID.fullmatch(grid[key]):
            raise BudgetRejected("identidade_invalida", "Identidade orçamentária inválida.",
                                 f"{label}: {shape(grid[key])}")
    rows = grid["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
        raise BudgetRejected("quantidade_eventos", "Quantidade de eventos inválida.",
                             len(rows) if isinstance(rows, list) else "")
    ids, sequences = set(), set()
    for index, row in enumerate(rows, 1):
        if (not isinstance(row, list) or len(row) != 15
                or not all(isinstance(value, str) for value in row)
                or not NUMBER_ID.fullmatch(row[0]) or not NUMBER_ID.fullmatch(row[14])
                or len(row[1]) > 240 or any(v and not SSW_MONEY.fullmatch(v) for v in row[2:14])):
            raise BudgetRejected("linha_invalida", "Linha orçamentária inválida.", f"linha {index}, {bad_cell(row)}")
        if row[0] in ids or row[14] in sequences:
            raise BudgetRejected("evento_repetido", "Evento ou SEQ ambíguo na grade do SSW.",
                                 f"linha {index}, evento {row[0]}")
        ids.add(row[0])
        sequences.add(row[14])
    return grid


def parse_grid(html, year):
    fields = BudgetFields(html, {"seq_orcamento", "ano", "cod_fil_pgto"}).values
    blocks = re.findall(r'<xml\s+id=["\']xmlsr["\']\s*>(.*?)</xml\s*>', html, re.I | re.S)
    if fields["ano"] != f"{year % 100:02d}":
        raise BudgetRejected("exercicio_divergente", "A grade não corresponde ao exercício solicitado.",
                             fields["ano"] if fields["ano"].isdigit() else shape(fields["ano"]))
    if len(blocks) != 1 or "<!" in blocks[0]:
        raise BudgetRejected("grade_ausente", "A resposta não traz uma única grade orçamentária.", len(blocks))
    try:
        root = ET.fromstring(blocks[0])
    except ET.ParseError as exc:
        raise BudgetRejected("xml_invalido", "XML orçamentário inválido.",
                             "linha {}, coluna {}".format(*exc.position)) from None
    tags = [f"f{i}" for i in range(15)]
    if root.tag != "rs" or any(row.tag != "r" or [c.tag for c in row] != tags or any(len(c) for c in row) for row in root):
        raise BudgetRejected("estrutura_inesperada", "Estrutura inesperada na grade orçamentária.",
                             f"{shape(root.tag)}, {len(root)} linhas")
    rows = [[cell.text or "" for cell in row] for row in root]
    if fields["seq_orcamento"] == "0" and all(value == "0" for row in rows for value in row[2:14]):
        # Orçamento ainda não criado: o SSW devolve sequência 0 e "0" sem decimais em todos os meses.
        # Somente esse conjunto exato é lido como zero; qualquer mistura segue recusada em checked_grid.
        rows = [[*row[:2], *([",00"] * 12), row[14]] for row in rows]
    return checked_grid({"budget": fields["seq_orcamento"], "year": fields["ano"],
                         "branch": fields["cod_fil_pgto"], "rows": rows})


def created_budget(grid):
    return int(grid["budget"]) > 0


def wire(grid, value):
    """Texto da célula como o SSW a devolveu: sem orçamento criado, zero volta como "0", e não ",00"."""
    return "0" if value == ",00" and not created_budget(grid) else value


def consult(client, unit, year, *, include_totals=False, without_replica=False):
    if unit not in UNITS:
        raise ValueError("Unidade OP380 inválida.")
    client.post("/bin/menu01", {"act": "TRO", "f2": unit, "f3": "380", "dummy": dummy()}, retries=1)
    opening = client.post("/bin/ssw1155", {"sequencia": "380", "dummy": dummy()}, retries=1)
    form = BudgetFields(opening.content.decode("iso-8859-1"),
                        {"ano_busca", "unid_busca", "unidadeunid_busca", "ano_replica"}).values
    if form["unid_busca"] != unit or not form["unidadeunid_busca"].strip():
        raise BudgetUnitMismatch("A abertura não confirmou a unidade solicitada no SSW.")
    if not form["unidadeunid_busca"].isascii():
        raise BudgetRejected("rotulo_com_acento", "Encoding do rótulo da unidade ainda não homologado.")
    query = {"act": "ENV", "ano_busca": f"{year % 100:02d}", "unid_busca": form["unid_busca"],
             "unidadeunid_busca": form["unidadeunid_busca"]}
    if not without_replica:
        query["ano_replica"] = form["ano_replica"]
    response = client.post("/bin/ssw1155", {**query, "dummy": dummy()}, retries=1)
    html = response.content.decode("iso-8859-1")
    returned_units = re.findall(
        r'<div\b[^>]*>\s*Unidade:\s*</div>\s*<div\b[^>]*>\s*([A-Z0-9]{3})\s*</div>',
        html, re.I,
    )
    if returned_units != [unit]:
        raise BudgetUnitMismatch("A grade retornada não confirmou a unidade solicitada no SSW.")
    grid = parse_grid(html, year)
    return (grid, form_totals(html)) if include_totals else grid


def amount(value):
    return Decimal(value.replace(".", "").replace(",", ".") if value else "0").quantize(CENT)


def same_grid(left, right):
    """Compara toda a grade por código e SEQ, mantendo vazio distinto de zero."""
    def comparable(grid):
        checked_grid(grid)
        return (grid["budget"], grid["year"], grid["branch"], {
            (row[0], row[14]): (row[1], tuple(amount(v) if v else None for v in row[2:14]))
            for row in grid["rows"]
        })
    return comparable(left) == comparable(right)


def expected_after_save(before, proposed):
    """Aplica a materialização do servidor somente a eventos antes vazios e editados."""
    previous = {(row[0], row[14]): row for row in checked_grid(before)["rows"]}
    rows = []
    for row in checked_grid(proposed)["rows"]:
        old = previous.get((row[0], row[14]))
        if old is not None and not any(old[2:14]) and any(row[2:14]):
            row = [*row[:2], *(value or "0,00" for value in row[2:14]), row[14]]
        else:
            row = row.copy()
        rows.append(row)
    return {**proposed, "rows": rows}


def saved_as_proposed(before, proposed, observed):
    """Confere a grade relida depois do envio contra a prévia inteira.

    Orçamento existente: igualdade estrita, inclusive do número. Primeira gravação: o SSW atribui
    um número novo e pode devolver vazias as células zeradas; filial, exercício, eventos, SEQ,
    descrições e os valores de todas as células precisam coincidir.
    """
    if created_budget(before):
        return same_grid(observed, expected_after_save(before, proposed))

    def cells(grid):
        return {(row[0], row[14]): (row[1], tuple(amount(value) for value in row[2:14]))
                for row in checked_grid(grid)["rows"]}
    return (created_budget(checked_grid(observed)) and not created_budget(proposed)
            and (observed["year"], observed["branch"]) == (before["year"], before["branch"])
            and (proposed["year"], proposed["branch"]) == (before["year"], before["branch"])
            and cells(observed) == cells(proposed))


def simulation(records, grid):
    checked_grid(grid)
    expected = {**grid, "rows": [row.copy() for row in grid["rows"]]}
    by_code = {row[0]: row for row in expected["rows"]}
    details, errors, warnings, exclusive = [], [], [], []
    for code, (description, *values) in records.items():
        row = by_code.get(code)
        if row is None:
            if any(Decimal(value) != 0 for value in values):
                errors.append(f"Evento {code} ausente no SSW com acréscimo previsto.")
            else:
                warnings.append(f"Evento {code} ausente no SSW com todos os meses zerados.")
            exclusive.append({"source": "Planilha", "event": code, "description": description, "months": values})
        for i, value in enumerate(values, 2):
            addition = Decimal(value)
            if not addition:
                continue
            before = amount(row[i]) if row else None
            after = before + addition if before is not None else None
            if row:
                row[i] = str(after).replace(".", ",")
                if not SSW_MONEY.fullmatch(row[i]):
                    errors.append(f"Valor final fora da faixa no evento {code}, {MONTHS[i - 2]}.")
            details.append({"event": code, "description": description, "month": MONTHS[i - 2],
                            "before": str(before) if before is not None else None, "addition": str(addition),
                            "expected": str(after) if after is not None else None})
    exclusive.extend({"source": "SSW", "event": row[0], "description": row[1], "months": row[2:14]}
                     for row in grid["rows"] if row[0] not in records)
    edited = {change["event"] for change in details if change["before"] is not None}
    for row in grid["rows"]:
        if row[0] in edited and any(row[2:14]) and not all(row[2:14]):
            # A materialização observada no SSW cobre eventos antes vazios. Aqui a conferência
            # pós-gravação continua estrita e bloqueia qualquer zero não previsto.
            warnings.append(f"Evento {row[0]} tem meses vazios e preenchidos; confira a reconsulta após gravar.")
    return {"before": grid, "expected": expected, "changes": details, "errors": sorted(set(errors)),
            "warnings": warnings, "exclusive": exclusive}


def form_totals(html):
    fields = [f"tot_{month.lower()}" for month in MONTHS]
    values = BudgetFields(html, set(fields)).values
    totals = tuple(values[field] for field in fields)
    if any(value and not SSW_MONEY.fullmatch(value) for value in totals):
        raise ValueError("Totais originais da OP380 inválidos.")
    return totals


def _group_money(number):
    return format(number, ",.2f").translate(str.maketrans(",.", ".,"))


def controlled_preview(grid, event, month, increment, nonce, *, initial_totals):
    """Prepara um único acréscimo local. Não envia o formulário."""
    checked_grid(grid)
    if month not in MONTHS:
        raise ValueError("Mês inválido.")
    value = decimal_value(increment)
    if value <= 0:
        raise ValueError("Informe um acréscimo positivo.")
    position = next((i for i, row in enumerate(grid["rows"]) if row[0] == event), None)
    if position is None:
        raise ValueError("O evento selecionado não existe na grade.")
    idx = MONTHS.index(month)
    if len(initial_totals) != len(MONTHS) or any(
        not total or not SSW_MONEY.fullmatch(total)
        or amount(total) != sum(amount(other[index + 2]) for other in grid["rows"])
        for index, total in enumerate(initial_totals)
    ):
        raise ValueError("Os totais originais não correspondem à grade completa.")
    row = grid["rows"][position]
    increments = ["0.00"] * len(MONTHS)
    increments[idx] = str(value)
    snapshot = simulation({event: [row[1], *increments]}, grid)
    if snapshot["errors"] or len(snapshot["changes"]) != 1:
        raise ValueError("A prévia controlada não corresponde a um único acréscimo válido.")
    changed = snapshot["expected"]["rows"][position][idx + 2]
    snapshot["expected"]["rows"][position][idx + 2] = _group_money(amount(changed))
    page = position // FORM_PAGE_SIZE
    payload = encode_captured_form(captured_form(snapshot["expected"], nonce, initial_totals=initial_totals,
                                                 recalculated=(month,), page=page))
    verify_financial_payload(snapshot["expected"], payload, page)
    snapshot["expected"] = expected_after_save(grid, snapshot["expected"])
    return snapshot, payload


def captured_form(grid, nonce, *, initial_totals=None, recalculated=(), page=0):
    """Modelo offline do DOM e de sendXML, para uma página da grade renderizada."""
    checked_grid(grid)
    rows = grid["rows"]
    if not isinstance(page, int) or not 0 <= page * FORM_PAGE_SIZE < len(rows):
        raise ValueError("Página fora da grade OP380.")
    if set(recalculated) - set(MONTHS):
        raise ValueError("Mês recalculado inválido.")
    if initial_totals is None:
        initial_totals = tuple(_group_money(sum(amount(r[i]) for r in rows)) for i in range(2, 14))
    if len(initial_totals) != len(MONTHS) or any(v and not SSW_MONEY.fullmatch(v) for v in initial_totals):
        raise ValueError("Totais originais da OP380 inválidos.")
    totals = []
    for index, (month, original) in enumerate(zip(MONTHS, initial_totals), 2):
        if month in recalculated:
            original = format(sum(amount(row[index]) for row in rows), ".2f").replace(".", ",")
        if original:
            totals.append(("tot_" + month.lower(), original))
    action = "SRENV|" + "|".join("@".join([row[14], *(wire(grid, value) for value in row[2:14])]) for row in rows)
    visible = rows[page * FORM_PAGE_SIZE:(page + 1) * FORM_PAGE_SIZE]
    return [("act", action), *totals,
            *(("", _group_money(amount(value))) for row in visible for value in row[2:14] if value),
            ("seq_orcamento", grid["budget"]), ("ano", grid["year"]), ("cod_fil_pgto", grid["branch"]), ("dummy", nonce)]


def encode_captured_form(fields):
    """Codifica o modelo offline observado para comparação com fixtures."""
    return "&".join(
        f"{quote_plus(name, encoding='iso-8859-1')}={quote_plus(value, safe='|@' if name == 'act' else '', encoding='iso-8859-1')}"
        for name, value in fields
    ).encode("ascii")


def verify_financial_payload(grid, payload, page):
    """Confere o corpo codificado contra a grade inteira e a página renderizada."""
    checked_grid(grid)
    if not 0 <= page * FORM_PAGE_SIZE < len(grid["rows"]):
        raise ValueError("Página fora da grade OP380.")
    fields = parse_qsl(payload.decode("ascii"), keep_blank_values=True, strict_parsing=True)
    names = [f"tot_{month.lower()}" for month in MONTHS]
    identifiers = [("seq_orcamento", grid["budget"]), ("ano", grid["year"]), ("cod_fil_pgto", grid["branch"])]
    if (len(fields) < 17 or fields[0][0] != "act" or fields[-4:-1] != identifiers
            or fields[-1][0] != "dummy" or not fields[-1][1].isdigit()):
        raise ValueError("Identidade ou estrutura do formulário OP380 divergente.")
    heading, *sent = fields[0][1].split("|")
    if heading != "SRENV" or [row.split("@") for row in sent] != [
            [r[14], *(wire(grid, value) for value in r[2:14])] for r in grid["rows"]]:
        raise ValueError("Grade completa divergente no formulário OP380.")
    for idx, ((name, value), expected_name) in enumerate(zip(fields[1:13], names, strict=True), 2):
        if (name != expected_name or not SSW_MONEY.fullmatch(value)
                or amount(value) != sum(amount(row[idx]) for row in grid["rows"])):
            raise ValueError("Total mensal divergente no formulário OP380.")
    visible = grid["rows"][page * FORM_PAGE_SIZE:(page + 1) * FORM_PAGE_SIZE]
    expected = [("", _group_money(amount(value))) for row in visible for value in row[2:14] if value]
    if fields[13:-4] != expected:
        raise ValueError("Campos renderizados divergentes no formulário OP380.")


def prepare_write(before, expected, totals, nonce):
    """Monta o único POST de gravação da unidade, inclusive com acréscimos em várias páginas.

    O ``sendXML`` original serializa em ``act`` o XML inteiro da grade, independentemente da
    página exibida (``rpp=100`` só limita os inputs recriados por ``fillTable2``). Por isso
    acréscimos distribuídos em páginas distintas seguem em um único envio, como faria o
    operador que edita as páginas e aciona Gravar uma vez. O Nexus não presume que o SSW aplique o
    corpo de forma atômica: a reconsulta integral classifica aplicação parcial como DIVERGENTE e a
    reserva impede qualquer reenvio automático.
    Células inalteradas seguem exatamente como o SSW as devolveu; somente as editadas são
    formatadas como o ``CurrencyEditControl``. Os campos anônimos refletem a última página
    editada e os totais dos meses alterados são recalculados sobre a grade completa.
    """
    checked_grid(before)
    checked_grid(expected)
    if (before["budget"], before["year"], before["branch"]) != (expected["budget"], expected["year"], expected["branch"]):
        raise ValueError("Identidade orçamentária divergente na prévia financeira.")
    if [(row[0], row[14]) for row in before["rows"]] != [(row[0], row[14]) for row in expected["rows"]]:
        raise ValueError("A prévia financeira não preserva eventos e SEQ da grade.")
    rows, changed = [], []
    for position, (old, new) in enumerate(zip(before["rows"], expected["rows"], strict=True)):
        if old[1] != new[1]:
            raise ValueError("A prévia financeira altera a descrição de um evento.")
        row = old.copy()
        for index in range(2, 14):
            previous, target = amount(old[index]), amount(new[index])
            if target < previous:
                raise ValueError("A prévia financeira não contém apenas acréscimos válidos.")
            if target != previous:
                row[index] = _group_money(target)
                changed.append((position, index))
        rows.append(row)
    if not changed:
        raise ValueError("A prévia financeira não contém apenas acréscimos válidos.")
    proposed = {**before, "rows": rows}
    pages = sorted({position // FORM_PAGE_SIZE for position, _ in changed})
    page = pages[-1]
    months = {MONTHS[index - 2] for _, index in changed}
    payload = encode_captured_form(captured_form(proposed, nonce, initial_totals=totals,
                                                recalculated=months, page=page))
    verify_financial_payload(proposed, payload, page)
    # Conferência independente: cada célula do act decodificado é a anterior mais o acréscimo autorizado.
    sent = parse_qsl(payload.decode("ascii"), keep_blank_values=True, strict_parsing=True)[0][1].split("|")[1:]
    for old, new, line in zip(before["rows"], expected["rows"], sent, strict=True):
        cells = line.split("@")
        if cells[0] != old[14] or any(
            (cells[i - 1] != wire(before, old[i])) if amount(old[i]) == amount(new[i]) else amount(cells[i - 1]) != amount(new[i])
            for i in range(2, 14)
        ):
            raise ValueError("Grade serializada diverge da prévia autorizada.")
    return proposed, payload, {"op380_pages": [p + 1 for p in pages], "op380_rendered_page": page + 1,
                               "op380_changed_cells": len(changed)}


def write_unit_once(client, unit, year, before, expected, *, check_cancel=lambda: None):
    """Reconsulta e envia uma única vez; resultado incerto nunca repete o POST."""
    checked_grid(before)
    checked_grid(expected)
    current, totals = consult(client, unit, year, include_totals=True, without_replica=True)
    if not same_grid(current, before) or any(
        not total or amount(total) != sum(amount(row[index]) for row in current["rows"])
        for index, total in enumerate(totals, 2)
    ):
        return {"op380_write_state": "SIMULACAO_EXPIRADA", "op380_grid": current,
                "op380_post_attempted": False}
    # Usa a representação textual recém-consultada: o SSW recebe de volta exatamente o que devolveu.
    proposed, payload, layout = prepare_write(current, expected, totals, dummy())
    check_cancel()
    proof = {"op380_payload_sha256": sha256(payload).hexdigest(), "op380_post_attempted": True, **layout}
    try:
        response = client.session.post(f"{client.base_url}/bin/ssw1155", data=payload,
                                       timeout=client.timeout, allow_redirects=False)
        proof["op380_http_status"] = response.status_code
        if not 200 <= response.status_code < 300:
            raise RuntimeError("Resposta financeira sem confirmação HTTP.")
    except Exception:
        # O envio pode ter sido aplicado no SSW. A próxima operação é somente leitura.
        pass
    try:
        observed, observed_totals = consult(client, unit, year, include_totals=True, without_replica=True)
        if any(not total or amount(total) != sum(amount(row[index]) for row in observed["rows"])
               for index, total in enumerate(observed_totals, 2)):
            return {**proof, "op380_write_state": "CONFERIR"}
        if saved_as_proposed(before, proposed, observed):
            state = "CONFIRMADA"
        elif same_grid(observed, before):
            state = "NAO_CONFIRMADA"
        else:
            state = "DIVERGENTE"
        return {**proof, "op380_write_state": state, "op380_grid": observed}
    except Exception:
        return {**proof, "op380_write_state": "CONFERIR"}
