from datetime import datetime

import pandas as pd
import requests

from operations.incidentes.debit_validator import validar_debito
from operations.incidentes.op101_history import OP101History
from operations.op930.parser import OCORRENCIAS_INTERESSE
from modules.local_agent.executor import failure_category, log_failure
from ssw.browser_transport import SSWBrowserAuthenticationError, SSWBrowserTransportError


def encontrar_coluna_ctrc(df: pd.DataFrame) -> str:
    possibilidades = [
        "CTRC",
        "SERIE_NUMERO_CTRC",
        "SERIE/NUMERO CTRC",
        "SERIE NUMERO CTRC",
    ]

    mapa = {
        str(col).strip().upper(): col
        for col in df.columns
    }

    for possibilidade in possibilidades:
        chave = possibilidade.upper()

        if chave in mapa:
            return mapa[chave]

    raise ValueError(
        f"Coluna CTRC não encontrada. Colunas: {list(df.columns)}"
    )


def formatar_data_hora(ocorrencia: dict | None) -> str:
    if not ocorrencia:
        return ""

    return str(
        ocorrencia.get("data_hora", "")
    ).strip()


def enriquecer_base_com_op101(
    df: pd.DataFrame,
    op101: OP101History,
    job=None,
    log_func=None,
    checkpoint=None,
    progress=None,
    check_cancel=lambda: None,
) -> pd.DataFrame:
    def log(msg: str) -> None:
        if log_func:
            log_func(msg)

        if job:
            from web.jobs import add_log
            add_log(job, msg)

    base = df.copy()

    coluna_ctrc = encontrar_coluna_ctrc(base)

    total = len(base)

    historicos_cache: dict[str, dict] = {}
    falhas_cache: dict[str, str] = {}
    falhas_consecutivas = 0
    ctrcs_consecutivos: list[str] = []
    consultas_op101 = 0
    consultas_retry = 0
    cache_hits = 0
    checkpoint_hits = 0
    base["STATUS_OP101"] = "PENDENTE"
    base["OC_ATUAL_OP101"] = ""
    base["DESCRICAO_OC_ATUAL_OP101"] = ""
    base["INCIDENTE_ATIVO"] = "NAO"
    base["STATUS_OPERACIONAL"] = "INDETERMINADO"
    base.attrs["op101_interrompida"] = False

    retry_ctrcs = set()

    def rows_and_retries():
        for position, (index, row) in enumerate(base.iterrows(), 1):
            yield position, index, row, False
        # Uma única passagem adicional por CTRC transitório. Duplicatas
        # reutilizam o mesmo resultado, inclusive uma falha definitiva.
        if retry_ctrcs:
            for ctrc in retry_ctrcs:
                falhas_cache.pop(ctrc, None)
            for index, row in base.iterrows():
                if str(row.get(coluna_ctrc, "")).strip() in retry_ctrcs:
                    yield total, index, row, True

    for posicao, indice, row, reconsulta in rows_and_retries():
        check_cancel()
        if progress and not reconsulta:
            progress(posicao - 1, total)
        ctrc = str(row.get(coluna_ctrc, "")).strip()

        if not ctrc:
            base.at[indice, "STATUS_OP101"] = "SEM_CTRC"
            base.at[indice, "ERRO_OP101"] = "CTRC não informado."

            base.at[
                indice,
                "TIPO_OPERACAO",
            ] = "NAO_IDENTIFICADO"

            base.at[
                indice,
                "STATUS_VALIDACAO_DEBITO",
            ] = "PENDENTE"

            base.at[
                indice,
                "DEBITO_VALIDADO",
            ] = "NAO"

            base.at[
                indice,
                "MOTIVO_VALIDACAO_DEBITO",
            ] = "CTRC não informado."

            base.at[
                indice,
                "REGRA_VALIDACAO_DEBITO",
            ] = "SEM_CTRC"

            continue

        mensagem = falhas_cache.get(ctrc)
        interromper = False
        etapa = "consulta"
        try:
            if mensagem is not None:
                cache_hits += 1
                raise ValueError(mensagem)
            if ctrc not in historicos_cache:
                try:
                    historico = checkpoint.load(ctrc) if checkpoint else None
                except (OSError, ValueError, RuntimeError) as exc:
                    log_failure("op101_checkpoint_leitura", exc, job_id=getattr(job, "agent_job_id", None))
                    historico = None
                if historico and "ultima_ocorrencia" not in historico:
                    historico = None
                if historico is None:
                    consultas_op101 += 1
                    if reconsulta:
                        consultas_retry += 1
                    log(f"Consultando OP101 | registro={posicao}/{total} | consulta={consultas_op101} | CTRC={ctrc}")
                    historico = op101.consultar_historico(serie_numero_ctrc=ctrc, limite=5)
                    if checkpoint:
                        try:
                            checkpoint.save(ctrc, historico)
                        except (OSError, TypeError, ValueError, RuntimeError) as exc:
                            log_failure("op101_checkpoint_gravacao", exc, job_id=getattr(job, "agent_job_id", None))
                    falhas_consecutivas = 0
                    ctrcs_consecutivos.clear()
                else:
                    checkpoint_hits += 1
                historicos_cache[ctrc] = historico
            else:
                cache_hits += 1

            etapa = "dataframe"
            historico = historicos_cache[ctrc]

            ocorrencias = historico["ocorrencias"]
            ultima = historico["ultima_ocorrencia"]
            ultimo_registro = historico.get(
                "ultimo_registro"
            )

            sequencial_ctrc = str(
                historico.get("sequencial", "")
            ).strip()

            tipo_operacao = str(
                historico.get(
                    "tipo_operacao",
                    "NAO_IDENTIFICADO",
                )
            ).strip().upper()

            if not tipo_operacao:
                tipo_operacao = "NAO_IDENTIFICADO"

            base.at[
                indice,
                "SEQUENCIAL_CTRC",
            ] = sequencial_ctrc

            base.at[
                indice,
                "TIPO_OPERACAO",
            ] = tipo_operacao

            base.at[
                indice,
                "OP101_ULTIMO_REGISTRO_DATA",
            ] = (
                ultimo_registro.get("data_hora", "")
                if ultimo_registro
                else ""
            )

            base.at[
                indice,
                "OP101_ULTIMO_REGISTRO_TEXTO",
            ] = (
                (
                    ultimo_registro.get(
                        "ocorrencia_original",
                        "",
                    )
                    + " "
                    + ultimo_registro.get(
                        "complemento",
                        "",
                    )
                ).strip()
                if ultimo_registro
                else ""
            )

            base.at[indice, "STATUS_OP101"] = "OK"
            base.at[indice, "ERRO_OP101"] = ""

            for ordem_ocorrencia in range(1, 6):
                ocorrencia = (
                    ocorrencias[ordem_ocorrencia - 1]
                    if len(ocorrencias) >= ordem_ocorrencia
                    else None
                )

                prefixo = f"OP101_OC_{ordem_ocorrencia}"

                if not ocorrencia:
                    base.at[
                        indice,
                        f"{prefixo}_CODIGO",
                    ] = ""

                    base.at[
                        indice,
                        f"{prefixo}_DATA_HORA",
                    ] = ""

                    base.at[
                        indice,
                        f"{prefixo}_USUARIO",
                    ] = ""

                    base.at[
                        indice,
                        f"{prefixo}_DESCRICAO",
                    ] = ""

                    base.at[
                        indice,
                        f"{prefixo}_COMPLEMENTO",
                    ] = ""

                    continue

                base.at[
                    indice,
                    f"{prefixo}_CODIGO",
                ] = ocorrencia.get("codigo", "")

                base.at[
                    indice,
                    f"{prefixo}_DATA_HORA",
                ] = ocorrencia.get("data_hora", "")

                base.at[
                    indice,
                    f"{prefixo}_USUARIO",
                ] = ocorrencia.get("usuario", "")

                base.at[
                    indice,
                    f"{prefixo}_DESCRICAO",
                ] = ocorrencia.get("descricao", "")

                base.at[
                    indice,
                    f"{prefixo}_COMPLEMENTO",
                ] = ocorrencia.get("complemento", "")

            codigo_relatorio = str(
                row.get("_OC_NORMALIZADA", "")
            ).strip()

            codigo_ultima = (
                str(
                    ultima.get("codigo", "")
                ).strip()
                if ultima
                else ""
            )

            base.at[
                indice,
                "OC_RELATORIO",
            ] = codigo_relatorio

            base.at[
                indice,
                "OC_ULTIMA_OP101",
            ] = codigo_ultima
            base.at[indice, "OC_ATUAL_OP101"] = codigo_ultima
            base.at[indice, "DESCRICAO_OC_ATUAL_OP101"] = (
                str(ultima.get("descricao", "")).strip() if ultima else ""
            )
            base.at[indice, "INCIDENTE_ATIVO"] = (
                "SIM" if codigo_ultima in OCORRENCIAS_INTERESSE else "NAO"
            )
            base.at[indice, "STATUS_OPERACIONAL"] = (
                "ATIVO" if codigo_ultima in OCORRENCIAS_INTERESSE else
                "FORA_ESCOPO" if codigo_ultima else
                "INDETERMINADO" if len(ocorrencias) >= 5 else "SEM_HISTORICO"
            )

            ocorrencia_confere = (
                "SIM"
                if codigo_relatorio == codigo_ultima
                else "NAO"
            )

            base.at[
                indice,
                "OC_RELATORIO_CONFERE",
            ] = ocorrencia_confere

            etapa = "debito"
            decisao = validar_debito(
                ultima_ocorrencia=ultima,
                ocorrencia_relatorio_confere=ocorrencia_confere,
            )

            base.at[
                indice,
                "STATUS_VALIDACAO_DEBITO",
            ] = decisao["status"]

            base.at[
                indice,
                "DEBITO_VALIDADO",
            ] = (
                "SIM"
                if decisao["debito"]
                else "NAO"
            )

            base.at[
                indice,
                "MOTIVO_VALIDACAO_DEBITO",
            ] = decisao["motivo"]

            base.at[
                indice,
                "REGRA_VALIDACAO_DEBITO",
            ] = decisao["regra"]

        except Exception as exc:
            check_cancel()
            if mensagem is None:
                categoria = failure_category(exc)
                transitoria = OP101History.transient(exc)
                falhas_consecutivas = falhas_consecutivas + 1 if transitoria else 0
                if transitoria:
                    ctrcs_consecutivos.append(ctrc)
                else:
                    ctrcs_consecutivos.clear()
                status = getattr(getattr(exc, "response", None), "status_code", None)
                interromper = (
                    etapa != "consulta"
                    or isinstance(exc, SSWBrowserAuthenticationError)
                    or categoria in {"session_expired", "proxy", "tls"}
                    or status in {401, 403, 407, 429}
                    or not isinstance(exc, (ValueError, requests.RequestException, SSWBrowserTransportError))
                )
                if transitoria and not interromper and not reconsulta:
                    retry_ctrcs.add(ctrc)
                    if falhas_consecutivas >= 3:
                        # Três CTRCs com falha podem ser casos isolados. Antes de
                        # abrir o circuito, faça uma única nova consulta por CTRC.
                        # Se nenhuma recuperar, trate como indisponibilidade global.
                        recuperados = 0
                        for pendente in dict.fromkeys(ctrcs_consecutivos):
                            check_cancel()
                            consultas_op101 += 1
                            consultas_retry += 1
                            try:
                                recuperado = op101.consultar_historico(
                                    serie_numero_ctrc=pendente, limite=5)
                            except Exception as retry_exc:
                                if (isinstance(retry_exc, SSWBrowserAuthenticationError)
                                        or failure_category(retry_exc) in {"session_expired", "proxy", "tls"}
                                        or getattr(getattr(retry_exc, "response", None), "status_code", None)
                                        in {401, 403, 407, 429}
                                        or not OP101History.transient(retry_exc)):
                                    interromper = True
                                    break
                            else:
                                historicos_cache[pendente] = recuperado
                                falhas_cache.pop(pendente, None)
                                recuperados += 1
                                if checkpoint:
                                    try:
                                        checkpoint.save(pendente, recuperado)
                                    except (OSError, TypeError, ValueError, RuntimeError) as save_exc:
                                        log_failure("op101_checkpoint_gravacao", save_exc,
                                                    job_id=getattr(job, "agent_job_id", None))
                        if not recuperados:
                            interromper = True
                        else:
                            falhas_consecutivas = 0
                            ctrcs_consecutivos.clear()
                origem = etapa
                if etapa == "consulta":
                    origem = getattr(exc, "op101_phase", None) or (
                        "parsing" if isinstance(exc, ValueError) else
                        "http" if categoria != "internal" else "consulta"
                    )
                log_failure(f"op101_{origem}", exc, job_id=getattr(job, "agent_job_id", None))
                mensagem = ("Sessão SSW expirada." if categoria == "session_expired" else
                            "Falha na consulta OP101 (" + categoria + ").")
                falhas_cache[ctrc] = mensagem
            base.at[indice, "STATUS_OP101"] = "ERRO"
            base.at[indice, "ERRO_OP101"] = mensagem

            base.at[
                indice,
                "OP101_ULTIMO_REGISTRO_DATA",
            ] = ""

            base.at[
                indice,
                "OP101_ULTIMO_REGISTRO_TEXTO",
            ] = ""

            base.at[
                indice,
                "OC_ULTIMA_OP101",
            ] = ""
            base.at[indice, "OC_ATUAL_OP101"] = ""
            base.at[indice, "DESCRICAO_OC_ATUAL_OP101"] = ""
            base.at[indice, "INCIDENTE_ATIVO"] = "NAO"
            base.at[indice, "STATUS_OPERACIONAL"] = "INDETERMINADO"

            base.at[
                indice,
                "OC_RELATORIO_CONFERE",
            ] = ""

            base.at[
                indice,
                "STATUS_VALIDACAO_DEBITO",
            ] = "ERRO"

            base.at[
                indice,
                "DEBITO_VALIDADO",
            ] = "NAO"

            base.at[
                indice,
                "MOTIVO_VALIDACAO_DEBITO",
            ] = mensagem

            base.at[
                indice,
                "REGRA_VALIDACAO_DEBITO",
            ] = "ERRO_OP101"

            base.at[
                indice,
                "SEQUENCIAL_CTRC",
            ] = ""

            base.at[
                indice,
                "TIPO_OPERACAO",
            ] = "NAO_IDENTIFICADO"

            log(
                f"Erro OP101 | CTRC={ctrc} | {mensagem}"
            )
        if progress and not reconsulta:
            progress(posicao, total)
        if not reconsulta and (posicao % 100 == 0 or posicao == total):
            log(f"OP101 progresso registros={posicao}/{total} consultas={consultas_op101} "
                f"cache={cache_hits} checkpoints={checkpoint_hits}")
        if interromper:
            base.attrs["op101_interrompida"] = True
            break

    if progress and not base.attrs["op101_interrompida"]:
        progress(total, total)

    base.attrs["op101_metricas"] = {
        "registros": total,
        "ctrcs_unicos": base[coluna_ctrc].astype(str).str.strip().replace("", pd.NA).nunique(),
        "consultas": consultas_op101,
        "cache_hits": cache_hits,
        "checkpoint_hits": checkpoint_hits,
        "retries": consultas_retry,
    }
    return base
