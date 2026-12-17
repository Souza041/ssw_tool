from modules.local_agent.executor import failure_category, log_failure
from operations.incidentes.op101_history import OP101History
from pathlib import Path

import pandas as pd

from operations.incidentes.danfe_downloader import (
    XMLCTeDownloader,
    XMLIndisponivelSSW,
)
from operations.incidentes.enrich import (
    encontrar_coluna_ctrc,
)
from ssw.client import SSWClient


def _sanitized_failure_signature(exc: Exception) -> tuple[str, str]:
    cause = exc
    while cause.__cause__ is not None:
        cause = cause.__cause__
    trace = cause.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is None:
        return type(cause).__name__, "-"
    return type(cause).__name__, f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"


def baixar_xmls_cte(
    df: pd.DataFrame,
    client: SSWClient,
    output_dir: Path | str,
    job=None,
    log_func=None,
    apenas_debitos: bool = False,
    progress=None,
    check_cancel=lambda: None,
    checkpoint=None,
) -> pd.DataFrame:
    def log(msg: str) -> None:
        if log_func:
            log_func(msg)

        if job:
            from web.jobs import add_log
            add_log(job, msg)

    base = df.copy()

    coluna_ctrc = encontrar_coluna_ctrc(base)

    downloader = XMLCTeDownloader(
        client=client,
        output_dir=output_dir,
    )

    total = len(base)
    baixados_cache: dict[tuple[str, str], Path] = {}
    erros_cache: dict[tuple[str, str], tuple[str, str, str]] = {}
    downloads = cache_hits = checkpoint_hits = 0
    falhas_consecutivas = 0
    base["STATUS_DOWNLOAD_XML"] = "PENDENTE"

    for posicao, (indice, row) in enumerate(
        base.iterrows(),
        start=1,
    ):
        check_cancel()
        if progress is not None:
            progress(posicao - 1)
        ctrc = str(
            row.get(coluna_ctrc, "")
        ).strip()

        sequencial = str(
            row.get("SEQUENCIAL_CTRC", "")
        ).strip()

        debito_validado = (
            str(
                row.get(
                    "DEBITO_VALIDADO",
                    "",
                )
            )
            .strip()
            .upper()
        )

        base.at[
            indice,
            "STATUS_DOWNLOAD_XML",
        ] = ""

        base.at[
            indice,
            "ERRO_DOWNLOAD_XML",
        ] = ""
        base.at[indice, "TIPO_ERRO_DOWNLOAD_XML"] = ""
        base.at[indice, "ORIGEM_ERRO_DOWNLOAD_XML"] = ""

        base.at[
            indice,
            "ARQUIVO_ZIP_CTE",
        ] = ""

        if apenas_debitos and debito_validado != "SIM":
            base.at[
                indice,
                "STATUS_DOWNLOAD_XML",
            ] = "IGNORADO_NAO_DEBITO"

            continue

        if not sequencial:
            base.at[
                indice,
                "STATUS_DOWNLOAD_XML",
            ] = "SEM_SEQUENCIAL"

            base.at[
                indice,
                "ERRO_DOWNLOAD_XML",
            ] = (
                "Sequencial do CTRC não informado."
            )

            continue

        document_key = (ctrc, sequencial)

        if document_key in erros_cache:
            cache_hits += 1
            base.at[
                indice,
                "STATUS_DOWNLOAD_XML",
            ] = "ERRO_CACHE"

            error, kind, origin = erros_cache[document_key]
            base.at[indice, "ERRO_DOWNLOAD_XML"] = error
            base.at[indice, "TIPO_ERRO_DOWNLOAD_XML"] = kind
            base.at[indice, "ORIGEM_ERRO_DOWNLOAD_XML"] = origin

            continue

        try:
            veio_do_cache = (
                document_key in baixados_cache
            )

            if not veio_do_cache:
                restored = None
                if checkpoint is not None:
                    try:
                        restored = checkpoint.restore(ctrc, sequencial, output_dir)
                    except (OSError, ValueError, RuntimeError) as exc:
                        log_failure("xml_checkpoint_leitura", exc, job_id=getattr(job, "agent_job_id", None))
                if restored is None:
                    downloads += 1
                    log(f"Baixando XML | registro={posicao}/{total} | download={downloads} | CTRC={ctrc} | sequencial={sequencial}")
                else:
                    checkpoint_hits += 1
                arquivo = restored or downloader.baixar(sequencial=sequencial, ctrc=ctrc)
                if restored is None:
                    falhas_consecutivas = 0
                baixados_cache[document_key] = arquivo
                if restored is None and checkpoint is not None:
                    try:
                        checkpoint.remember(ctrc, sequencial, arquivo)
                    except (OSError, ValueError, RuntimeError) as exc:
                        log_failure("xml_checkpoint_gravacao", exc, job_id=getattr(job, "agent_job_id", None))

            if veio_do_cache:
                cache_hits += 1
            arquivo_zip = baixados_cache[document_key]

            base.at[
                indice,
                "STATUS_DOWNLOAD_XML",
            ] = (
                "CACHE"
                if veio_do_cache
                else "OK"
            )

            base.at[
                indice,
                "ARQUIVO_ZIP_CTE",
            ] = str(arquivo_zip)

        except XMLIndisponivelSSW:
            falhas_consecutivas = 0
            base.at[indice, "STATUS_DOWNLOAD_XML"] = "INDISPONIVEL_SSW"
            base.at[indice, "ERRO_DOWNLOAD_XML"] = "SSW confirmou ausência de XML (HTTP 204)."
            log(f"XML indisponível no SSW | CTRC={ctrc} | sequencial={sequencial}")

        except Exception as exc:
            check_cancel()
            category = failure_category(exc)
            log_failure("xml_download", exc, job_id=getattr(job, "agent_job_id", None))
            if category in {"session_expired", "proxy", "tls"} or getattr(
                getattr(exc, "response", None), "status_code", None
            ) in {401, 403, 407, 429}:
                raise
            falhas_consecutivas = falhas_consecutivas + 1 if OP101History.transient(exc) else 0
            mensagem_erro = f"Falha no download XML ({category})."
            kind, origin = _sanitized_failure_signature(exc)
            erros_cache[document_key] = (mensagem_erro, kind, origin)

            base.at[
                indice,
                "STATUS_DOWNLOAD_XML",
            ] = "ERRO"

            base.at[
                indice,
                "ERRO_DOWNLOAD_XML",
            ] = mensagem_erro
            base.at[indice, "TIPO_ERRO_DOWNLOAD_XML"] = kind
            base.at[indice, "ORIGEM_ERRO_DOWNLOAD_XML"] = origin

            log(
                f"Erro ao baixar XML | "
                f"CTRC={ctrc} | "
                f"sequencial={sequencial} | "
                f"erro={mensagem_erro}"
            )

            if falhas_consecutivas >= 3:
                log("Download XML interrompido após falhas de comunicação consecutivas.")
                base.attrs["xml_download_interrompido"] = True
                base.attrs["xml_metricas"] = {"registros": total, "downloads": downloads,
                                              "cache_hits": cache_hits, "checkpoint_hits": checkpoint_hits,
                                              "tentativas_http": getattr(downloader, "http_attempts", None)}
                return base

    check_cancel()
    if progress is not None:
        progress(total)
    base.attrs["xml_download_interrompido"] = False
    base.attrs["xml_metricas"] = {"registros": total, "downloads": downloads,
                                  "cache_hits": cache_hits, "checkpoint_hits": checkpoint_hits,
                                  "tentativas_http": getattr(downloader, "http_attempts", None)}
    return base
