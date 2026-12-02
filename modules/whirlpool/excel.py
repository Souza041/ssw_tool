import hashlib
import math
import re
from collections import defaultdict
from datetime import date, datetime
from email.errors import HeaderParseError
from email.headerregistry import Address
from pathlib import Path

from openpyxl import load_workbook

from modules.whirlpool.schemas import EstadoEnvio, ResumoTransporte


ABA_BASE = "BASE"
ABA_EMAIL = "email"
COLUNAS_BASE = (
    "OI", "Transportes", "COLETAS", "Chave", "plantas",
    "data de coleta", "NF", "Cliente", "Cidade", "UF", "SIGLA",
)
COLUNAS_EMAIL = ("SIGLA", "E-MAIL")
COLUNA_EMAIL_ENVIADO = "EMAIL ENVIADO"
COLUNA_ESTADO = "STATUS WHIRLPOOL"
COLUNA_IDEMPOTENCIA = "CHAVE IDEMPOTENCIA"
CAMPOS_COMERCIAIS = {
    "coletas": "COLETAS", "transporte": "Transportes", "oi": "OI",
    "nf": "NF", "chave": "Chave", "prazo": "data de coleta", "planta": "plantas",
}


class PlanilhaWhirlpoolInvalida(ValueError):
    pass


def _normalizar(value) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    text = str(value).strip()
    return text[:-2] if re.fullmatch(r"[+-]?\d+\.0", text) else text


def _texto_celula(cell) -> str:
    value = cell.value
    pattern = cell.number_format.split(";", 1)[0].lower()
    if isinstance(value, date):
        date_pattern = re.match(r"^(?:d{1,2}|m{1,2}|y{2,4})([-/.])(?:d{1,2}|m{1,2}|y{2,4})\1(?:d{1,2}|m{1,2}|y{2,4})", pattern)
        if not date_pattern:
            return value.strftime("%d/%m/%Y")
        fmt = re.sub(r"d+|m+|y+", lambda match: {
            "d": "%d", "m": "%m", "y": "%Y" if len(match[0]) == 4 else "%y",
        }[match[0][0]], date_pattern[0])
        if isinstance(value, datetime) and "h" in pattern[date_pattern.end():]:
            fmt += " %H:%M" + (":%S" if "s" in pattern[date_pattern.end():] else "")
        return value.strftime(fmt)
    text = _normalizar(value)
    if type(value) in (int, float) and text.isdecimal() and re.fullmatch(r"0+", pattern):
        return text.zfill(len(pattern))
    return text


def _header_key(value) -> str:
    return " ".join(_normalizar(value).split()).casefold()


def _headers(sheet) -> dict[str, int]:
    result = {}
    for column, cell in enumerate(sheet[1], start=1):
        key = _header_key(cell.value)
        if not key:
            continue
        if key in result:
            raise PlanilhaWhirlpoolInvalida("A planilha possui cabeçalho duplicado.")
        result[key] = column
    return result


def _require_columns(headers: dict[str, int], required: tuple[str, ...], sheet: str) -> None:
    missing = [name for name in required if _header_key(name) not in headers]
    if missing:
        raise PlanilhaWhirlpoolInvalida(
            f"Aba {sheet}: colunas obrigatórias ausentes: {', '.join(missing)}."
        )


def separar_destinatarios(value) -> tuple[str, ...]:
    candidates = [item.strip() for item in re.split(r"[;,]", _normalizar(value))]
    valid = []
    for candidate in candidates:
        if not candidate:
            continue
        try:
            address = Address(addr_spec=candidate)
            if not address.username or "." not in address.domain:
                raise ValueError
        except (ValueError, IndexError, HeaderParseError):
            raise ValueError("Há destinatário inválido.") from None
        valid.append(candidate.casefold())
    return tuple(dict.fromkeys(valid))


def _sent(value) -> bool:
    return _header_key(value) in {"sim", "ok", "enviado", "true", "1"}


def _operation_key(row: dict, recipients: tuple[str, ...]) -> str:
    fields = (
        row.get("Transportes"), row.get("OI"), row.get("NF"),
        row.get("Chave"), row.get("COLETAS"), *sorted(recipients),
    )
    # Preserve o cálculo usado pelos registros de deduplicação já gravados.
    canonical = "\x1f".join(" ".join(str(value or "").strip().split()).casefold() for value in fields)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def simular_planilha(input_path: Path, result_path: Path) -> dict:
    try:
        workbook = load_workbook(input_path)
    except Exception as exc:
        raise PlanilhaWhirlpoolInvalida("Arquivo XLSX inválido ou corrompido.") from exc

    try:
        if ABA_BASE not in workbook.sheetnames or ABA_EMAIL not in workbook.sheetnames:
            missing = [name for name in (ABA_BASE, ABA_EMAIL) if name not in workbook.sheetnames]
            raise PlanilhaWhirlpoolInvalida(
                f"Abas obrigatórias ausentes: {', '.join(missing)}."
            )

        base = workbook[ABA_BASE]
        email = workbook[ABA_EMAIL]
        base_headers = _headers(base)
        email_headers = _headers(email)
        _require_columns(base_headers, COLUNAS_BASE, ABA_BASE)
        _require_columns(email_headers, COLUNAS_EMAIL, ABA_EMAIL)

        email_map: dict[str, tuple[str, ...]] = {}
        email_errors = {}
        for row_number in range(2, email.max_row + 1):
            acronym = _header_key(email.cell(row_number, email_headers["sigla"]).value)
            if not acronym:
                continue
            try:
                recipients = separar_destinatarios(email.cell(row_number, email_headers["e-mail"]).value)
            except ValueError:
                email_errors[acronym] = "Destinatário inválido na aba email."
                continue
            if acronym in email_map and set(email_map[acronym]) != set(recipients):
                email_errors[acronym] = "SIGLA duplicada com destinatários conflitantes."
            email_map.setdefault(acronym, recipients)

        for name in (COLUNA_ESTADO, COLUNA_IDEMPOTENCIA):
            key = _header_key(name)
            if key not in base_headers:
                column = base.max_column + 1
                base.cell(1, column, name)
                base_headers[key] = column

        sent_column = base_headers.get(_header_key(COLUNA_EMAIL_ENVIADO))
        grouped = defaultdict(lambda: {
            "recipients": set(), "total": 0, "pending": 0, "sent": 0, "errors": 0,
        })
        operations = []
        for row_number in range(2, base.max_row + 1):
            row = {
                name: base.cell(row_number, base_headers[_header_key(name)]).value
                for name in COLUNAS_BASE
            }
            if not any(_normalizar(value) for value in row.values()):
                continue

            cells = {key: base.cell(row_number, base_headers[_header_key(name)])
                     for key, name in CAMPOS_COMERCIAIS.items()}
            commercial = {key: _texto_celula(cell) for key, cell in cells.items()}
            transport = commercial["transporte"] or "(sem transporte)"
            acronym = _header_key(row["SIGLA"])
            recipients = email_map.get(acronym, ()) if acronym not in email_errors else ()
            already_sent = bool(
                sent_column and _sent(base.cell(row_number, sent_column).value)
            )
            if already_sent:
                state = EstadoEnvio.ENVIADO
                message = "Transporte já marcado como enviado na planilha de origem."
            elif not commercial["planta"] or not commercial["transporte"]:
                state = EstadoEnvio.ERRO
                message = "Planta e transporte são obrigatórios."
            elif any(type(cell.value) in (int, float) and abs(cell.value) >= 10**15
                     for key, cell in cells.items() if key != "prazo"):
                state = EstadoEnvio.ERRO
                message = "Identificador numérico sem precisão garantida. Informe-o como texto."
            elif acronym in email_errors:
                state = EstadoEnvio.ERRO
                message = email_errors[acronym]
            elif not recipients:
                state = EstadoEnvio.ERRO
                message = "Destinatário não encontrado para a SIGLA informada."
            else:
                state = EstadoEnvio.PENDENTE
                message = "Simulação concluída; nenhum e-mail foi enviado."

            key = _operation_key(row, recipients)
            base.cell(row_number, base_headers[_header_key(COLUNA_ESTADO)], state.value)
            base.cell(row_number, base_headers[_header_key(COLUNA_IDEMPOTENCIA)], key)

            bucket = grouped[transport]
            bucket["recipients"].update(recipients)
            bucket["total"] += 1
            if state is EstadoEnvio.PENDENTE:
                bucket["pending"] += 1
            elif state is EstadoEnvio.ENVIADO:
                bucket["sent"] += 1
            else:
                bucket["errors"] += 1
            operations.append({
                "linha": row_number,
                "transporte": transport,
                "planta": commercial["planta"],
                "campos_comerciais": commercial,
                "par_anterior": [" ".join(str(row[name] or "").strip().split()).casefold()
                                 for name in ("plantas", "Transportes")],
                "destinatarios": list(recipients),
                "estado": state.value,
                "mensagem": message,
                "chave_idempotencia": key,
            })

        result_path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(result_path)
    finally:
        workbook.close()
    summaries = [
        ResumoTransporte(
            transporte=transport,
            destinatarios=tuple(sorted(data["recipients"])),
            total_linhas=data["total"],
            pendentes=data["pending"],
            ja_enviados=data["sent"],
            erros=data["errors"],
        ).as_dict()
        for transport, data in sorted(grouped.items())
    ]
    return {
        "total_linhas": len(operations),
        "total_transportes": len(summaries),
        "resumo_transportes": summaries,
        "operacoes": operations,
    }


def salvar_relatorio_envio(input_path: Path, output_path: Path, resultados: list[dict]) -> None:
    workbook = load_workbook(input_path)
    try:
        base = workbook[ABA_BASE]
        headers = _headers(base)
        column = headers.get(_header_key(COLUNA_EMAIL_ENVIADO))
        if column is None:
            column = base.max_column + 1
            base.cell(1, column, COLUNA_EMAIL_ENVIADO)
        for result in resultados:
            for row in result["linhas"]:
                base.cell(row, headers[_header_key(COLUNA_ESTADO)], result["estado"])
                if result["estado"] == EstadoEnvio.ENVIADO.value:
                    base.cell(row, column, "OK")
        workbook.save(output_path)
    finally:
        workbook.close()


def carregar_transportes_portal(input_path: Path) -> list[tuple[str, str]]:
    """Lê somente planta/transporte para homologação; não altera a planilha."""
    try:
        workbook = load_workbook(input_path, read_only=True, data_only=True)
    except Exception as exc:
        raise PlanilhaWhirlpoolInvalida("Arquivo XLSX inválido ou corrompido.") from exc
    try:
        if ABA_BASE not in workbook.sheetnames:
            raise PlanilhaWhirlpoolInvalida("Aba BASE não encontrada.")
        base = workbook[ABA_BASE]
        headers = _headers(base)
        _require_columns(headers, ("Transportes", "plantas"), ABA_BASE)
        items = []
        seen = set()
        for row_number in range(2, base.max_row + 1):
            transporte = _normalizar(
                base.cell(row_number, headers[_header_key("Transportes")]).value
            )
            planta = _normalizar(
                base.cell(row_number, headers[_header_key("plantas")]).value
            )
            if not transporte and not planta:
                continue
            if not transporte or not planta:
                continue
            key = (planta.casefold(), transporte.casefold())
            if key not in seen:
                seen.add(key)
                items.append((planta, transporte))
        if not items:
            raise PlanilhaWhirlpoolInvalida(
                "Nenhum transporte válido para homologação do portal."
            )
        return items
    finally:
        workbook.close()
