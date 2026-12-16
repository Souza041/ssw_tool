"""Classificação conservadora da cobertura XML do relatório OP930."""

from collections import Counter

import pandas as pd


PROCESSED = "PROCESSADO"
UNAVAILABLE = "INDISPONIVEL_COMPROVADO"
NOT_APPLICABLE = "NAO_APLICAVEL"
TEMPORARY = "FALHA_TEMPORARIA"
PROCESSING = "FALHA_PROCESSAMENTO"
UNKNOWN = "CAUSA_DESCONHECIDA"
PENDING = frozenset({TEMPORARY, PROCESSING, UNKNOWN})


def download_pendencies_are_publishable(base: pd.DataFrame, *, finished: bool) -> bool:
    """Aceita só falhas isoladas de download após percorrer o lote inteiro."""
    if not finished or base.empty or "COBERTURA_XML" not in base:
        return False
    pending = base["COBERTURA_XML"].isin(PENDING)
    if not pending.any():
        return True
    if not base["COBERTURA_XML"].eq(PROCESSED).any():
        return False  # Todas as tentativas de download falharam: falha sistêmica possível.
    return bool(
        base.loc[pending, "STATUS_DOWNLOAD_XML"].isin({"ERRO", "ERRO_CACHE"}).all()
        and base.loc[pending, "STATUS_PARSER_XML"].eq("IGNORADO_DOWNLOAD").all()
    )


def classify_xml(download: object, parser: object, error: object = "") -> str:
    download = "" if pd.isna(download) else str(download).strip().upper()
    parser = "" if pd.isna(parser) else str(parser).strip().upper()
    error = "" if pd.isna(error) else str(error).strip().lower()
    if download in {"OK", "CACHE"} and parser in {"OK", "CACHE"}:
        return PROCESSED
    if download == "INDISPONIVEL_SSW":
        return UNAVAILABLE
    if download == "IGNORADO_NAO_DEBITO":
        return NOT_APPLICABLE
    if download in {"ERRO", "ERRO_CACHE"}:
        return (TEMPORARY if any(f"({category})" in error for category in (
            "timeout", "connection", "dns", "proxy", "tls", "http", "transport",
        )) else UNKNOWN)
    if parser in {"ERRO", "ERRO_CACHE", "SEM_ARQUIVO"}:
        return PROCESSING
    return UNKNOWN


def with_xml_coverage(base: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    result = base.copy()
    download = result.get("STATUS_DOWNLOAD_XML", pd.Series("", index=result.index))
    parser = result.get("STATUS_PARSER_XML", pd.Series("", index=result.index))
    error = result.get("ERRO_DOWNLOAD_XML", pd.Series("", index=result.index))
    result["COBERTURA_XML"] = [classify_xml(a, b, c) for a, b, c in zip(download, parser, error)]
    counts = dict(Counter(result["COBERTURA_XML"]))
    return result, counts
