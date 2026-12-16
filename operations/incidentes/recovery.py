"""Retomada isolada dos XMLs pendentes de uma auditoria OP930 existente."""

from pathlib import Path

import pandas as pd

from operations.incidentes.exporter import exportar_incidentes
from operations.incidentes.xml_coverage import PENDING, with_xml_coverage
from operations.incidentes.xml_enricher import baixar_xmls_cte
from operations.incidentes.xml_parser_enricher import enriquecer_base_com_xml_cte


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
