"""Retomada isolada dos XMLs pendentes de uma auditoria OP930 existente."""

from pathlib import Path

import pandas as pd

from operations.incidentes.exporter import exportar_incidentes
from operations.incidentes.xml_coverage import (
    PENDING, download_pendencies_are_publishable, with_xml_coverage,
)
from operations.incidentes.xml_enricher import baixar_xmls_cte
from operations.incidentes.xml_parser_enricher import enriquecer_base_com_xml_cte
from modules.incidentes.integridade import validar_identidade_origem_disponivel


def recuperar_xmls_pendentes(
    auditoria: Path, *, client, output_dir: Path, checkpoint=None,
    expected_rows: int, extraction_verified: bool, job=None,
) -> tuple[Path, dict[str, int]]:
    """Produz nova auditoria; não publica nem modifica o artefato original.

    A verificação da extração OP930 precisa vir do manifesto da execução original.
    Um XLSX isolado não comprova que todos os grupos foram extraídos.
    """
    if not extraction_verified:
        raise ValueError("Integridade da extração OP930 original não comprovada.")
    if expected_rows <= 0:
        raise ValueError("Total esperado de registros inválido.")
    auditoria = Path(auditoria).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    target = output_dir / "incidentes_op930_auditoria_recuperada.xlsx"
    if target == auditoria:
        raise ValueError("A auditoria original deve ser preservada.")
    base = pd.read_excel(auditoria, sheet_name="AUDITORIA").fillna("")
    if len(base) != expected_rows:
        raise ValueError("Contagem de registros diverge da execução original.")
    if "STATUS_OP101" not in base or not base["STATUS_OP101"].astype(str).eq("OK").all():
        raise ValueError("A auditoria contém consultas OP101 pendentes.")
    if "CTRC" not in base or "SEQUENCIAL_CTRC" not in base:
        raise ValueError("Chaves CTRC e sequencial ausentes na auditoria.")
    # Uma ocorrência OP930 pode conter várias notas para o mesmo CTRC.
    # Mantemos as linhas por posição e o downloader reaproveita o sequencial.
    base, _ = with_xml_coverage(base)
    pending = base["COBERTURA_XML"].isin(PENDING)
    if pending.any():
        subset = base.loc[pending].copy()
        subset = baixar_xmls_cte(
            df=subset, client=client, output_dir=output_dir / "xml",
            checkpoint=checkpoint, job=job, apenas_debitos=False,
        )
        subset = enriquecer_base_com_xml_cte(df=subset, job=job)
        if len(subset) != int(pending.sum()) or not subset.index.equals(base.loc[pending].index):
            raise ValueError("A recuperação alterou a identidade das linhas.")
        for column in subset.columns:
            if column not in base:
                base[column] = ""
            base.loc[subset.index, column] = subset[column]
    base, counts = with_xml_coverage(base)
    output_dir.mkdir(parents=True, exist_ok=True)
    exportar_incidentes(df=base, caminho_saida=target)
    return target, counts


def preparar_publicacao_existente(
    auditoria: Path, base_original: Path | None, volume: Path, *, output_dir: Path,
    expected_rows: int, extraction_verified: bool, download_finished_verified: bool,
) -> tuple[Path, Path, dict[str, int]]:
    """Prepara uma cópia publicável sem consultar SSW ou alterar snapshots ativos."""
    if not extraction_verified or not download_finished_verified:
        raise ValueError("Manifesto de extração e conclusão do download não comprovados.")
    auditoria = Path(auditoria).resolve(strict=True)
    base_original = Path(base_original).resolve(strict=True) if base_original is not None else None
    volume = Path(volume).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    if expected_rows <= 0 or any(output_dir / "incidentes_op930_validado.xlsx" == path for path in
                                  (auditoria, base_original, volume) if path is not None):
        raise ValueError("Destino ou total esperado inválido.")
    original = pd.read_excel(base_original) if base_original is not None else None
    atual = pd.read_excel(auditoria, sheet_name="AUDITORIA")
    base_volume = pd.read_excel(volume)
    if (original is not None and len(original) != expected_rows) or len(atual) != expected_rows:
        raise ValueError("Contagem OP930 original ou auditoria divergente.")
    if (base_volume.empty or "CTRC" not in base_volume or base_volume["CTRC"].isna().any()
            or base_volume["CTRC"].astype(str).str.strip().eq("").any()
            or base_volume["CTRC"].astype(str).duplicated().any()):
        raise ValueError("Base de volume OP930 ausente ou inválida.")
    if original is not None:
        validar_identidade_origem_disponivel(
            original=original, atual=atual, etapa="PUBLICACAO_EXISTENTE", log=lambda _: None,
        )
    elif "CTRC" not in atual or atual["CTRC"].isna().any():
        raise ValueError("Chaves CTRC ausentes na auditoria.")
    if "STATUS_OP101" not in atual or not atual["STATUS_OP101"].eq("OK").all():
        raise ValueError("Consultas OP101 incompletas na auditoria.")
    atual, counts = with_xml_coverage(atual)
    if not download_pendencies_are_publishable(atual, finished=True):
        raise ValueError("Falha XML estrutural ou processamento incompleto.")
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "incidentes_op930_validado.xlsx"
    exportar_incidentes(df=atual, caminho_saida=target)
    return target, volume, counts
