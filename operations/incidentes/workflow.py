from pathlib import Path
import shutil

import pandas as pd

import gc

from operations.op930.clientes import GRUPOS_ATIVOS_MVP
from operations.op930.parser import (
    extrair_volume_op930,
    tratar_op930,
)
from modules.incidentes.volume_publisher import (
    VolumePublisher,
)
from operations.op930.report import OP930Report
from operations.incidentes.enrich import enriquecer_base_com_op101
from operations.incidentes.op101_history import OP101History
from operations.incidentes.xlsx_fast import save_table
from operations.incidentes.analytics import preparar_base_analitica
from operations.incidentes.xml_enricher import baixar_xmls_cte
from operations.incidentes.publisher import IncidentPublisher
from ssw.client import SSWClient


from operations.op156.queue import RelatorioSemDados

from operations.incidentes.xml_parser_enricher import (enriquecer_base_com_xml_cte,)

from operations.incidentes.exporter import (exportar_incidentes,)

from modules.incidentes.mysql_gate import importar_snapshot_validado

from modules.incidentes.publicacao_integrada import (
    finalizar_publicacao_incidentes,
)

from modules.incidentes.integridade import (
    validar_identidade_origem_disponivel,
    validar_quantidade_linhas,
)

def executar_incidentes_op930(
    client: SSWClient,
    data_inicial: str,
    data_final: str,
    output_dir: Path,
    grupos: dict[str, list[str]] | None = None,
    timeout_seconds: int = 300,
    job=None,
    log_func=None,
    importar_mysql: bool = False,
    publicar=None,
    checkpoint=None,
    xml_checkpoint=None,
    resume_audit: Path | None = None,
    resume_volume: Path | None = None,
    resume_enriched: Path | None = None,
    expected_records: int | None = None,
    expected_volume: int | None = None,
) -> Path:
    def log(msg: str):
        if log_func:
            log_func(msg)

        if job:
            from web.jobs import add_log
            add_log(job, msg)

    grupos = grupos or GRUPOS_ATIVOS_MVP
    workspace = getattr(getattr(job, "context", None), "op930_workspace", None)

    def stage(name):
        if workspace is not None:
            workspace.put("stage", name)

    stage("extracao")

    bruto_dir = output_dir / "op930" / "bruto"
    tratado_dir = output_dir / "op930" / "tratado"
    consolidado_dir = output_dir / "op930" / "consolidado"

    bruto_dir.mkdir(parents=True, exist_ok=True)
    tratado_dir.mkdir(parents=True, exist_ok=True)
    consolidado_dir.mkdir(parents=True, exist_ok=True)

    op930 = OP930Report(client) if resume_audit is None else None

    bases = []
    volumes = []

    if resume_audit is not None or resume_volume is not None:
        stage("retomada_extracao")
        if (resume_audit is None or resume_volume is None or expected_records is None
                or expected_volume is None or expected_records <= 0 or expected_volume <= 0):
            raise ValueError("Recuperação requer auditoria, volume e contagens verificadas.")
        audit_source = pd.read_excel(resume_audit, sheet_name=0)
        volume_source = pd.read_excel(resume_volume, sheet_name=0)
        if (len(audit_source) != expected_records or len(volume_source) != expected_volume
                or "CTRC" not in audit_source or "CTRC" not in volume_source
                or audit_source["CTRC"].isna().any()
                or volume_source["CTRC"].isna().any()
                or volume_source["CTRC"].astype(str).duplicated().any()):
            raise ValueError("Auditoria ou volume incompatível com a execução original.")
        bases.append(audit_source)
        volumes.append(volume_source)
        log(f"Recuperando {expected_records} registros OP930 e {expected_volume} CTRCs de volume verificados.")

    total = 0 if resume_audit is not None else sum(len(cnpjs) for cnpjs in grupos.values())
    atual = 0
    falhas_extracao = []
    sem_dados = []
    extraidos = []

    if job:
        from web.jobs import set_progress
        # Uma etapa fica em aberto até sabermos a quantidade de consultas OP101.
        set_progress(job, 0, total + 1)

    for grupo, cnpjs in ({} if resume_audit is not None else grupos).items():
        for cnpj in cnpjs:
            atual += 1

            log(f"Gerando OP930 {atual}/{total} | {grupo} | {cnpj}")

            raw_name = f"raw:{grupo}:{cnpj}"
            restored = workspace.artifact(raw_name) if workspace is not None else None
            try:
                arquivo = restored[0] if restored else op930.gerar_e_baixar_por_cnpj(
                    output_dir=bruto_dir, data_inicial=data_inicial,
                    data_final=data_final, cnpj=cnpj, grupo=grupo,
                    timeout_seconds=timeout_seconds,
                )
                if workspace is not None and restored is None:
                    workspace.record_artifact(raw_name, arquivo)

            except RelatorioSemDados:
                sem_dados.append((grupo, cnpj))
                log(f"{grupo}: nenhum relatório encontrado para {cnpj}.")

                if job:
                    from web.jobs import set_progress
                    set_progress(job, atual, total + 1)

                continue

            except TimeoutError:
                falhas_extracao.append((grupo, cnpj, "TIMEOUT"))
                log(f"{grupo}: tempo limite ao aguardar relatório para {cnpj}.")

                if job:
                    from web.jobs import set_progress
                    set_progress(job, atual, total + 1)

                continue

            except Exception as exc:
                falhas_extracao.append((grupo, cnpj, str(exc)))
                log(
                    f"{grupo}: relatório não gerado ou falhou. "
                    f"Erro: {exc}"
                )

                if job:
                    from web.jobs import set_progress
                    set_progress(job, atual, total + 1)

                continue

            extraidos.append((grupo, cnpj))
            log(f"Arquivo baixado: {arquivo.name}")

            log(
                f"Extraindo volume bruto de {arquivo.name}..."
            )

            volume = extrair_volume_op930(
                file_path=arquivo,
                grupo=grupo,
                cnpj=cnpj,
            )

            quantidade_bruta = len(volume)

            log(
                f"{grupo}: "
                f"{quantidade_bruta} linhas na base bruta de volume."
            )

            if not volume.empty:
                if "CTRC" not in volume.columns:
                    raise ValueError(
                        f"Coluna CTRC não encontrada "
                        f"na base de volume de {grupo}."
                    )

                volume["CTRC"] = (
                    volume["CTRC"]
                    .fillna("")
                    .astype(str)
                    .str.strip()
                )

                volume = volume[
                    volume["CTRC"].ne("")
                    & volume["CTRC"].str.lower().ne("nan")
                ].copy()

                volume = (
                    volume
                    .drop_duplicates(
                        subset=["CTRC"],
                        keep="first",
                    )
                    .reset_index(drop=True)
                )

                log(
                    f"{grupo}: volume reduzido de "
                    f"{quantidade_bruta} para "
                    f"{len(volume)} CTRCs únicos."
                )

                if not volume.empty:
                    volumes.append(volume)

            log(
                f"{grupo}: {len(volume)} linhas "
                "na base bruta de volume."
            )

            log(f"Tratando relatório {arquivo.name}...")

            base = tratar_op930(
                file_path=arquivo,
                grupo=grupo,
                cnpj=cnpj,
            )

            log(f"Salvando arquivo tratado...")

            arquivo_tratado = tratado_dir / f"{arquivo.stem}_TRATADO.xlsx"

            base.to_excel(
                arquivo_tratado,
                index=False,
            )

            log(f"Arquivo tratado salvo: {arquivo_tratado.name}")

            log(f"{grupo}: {len(base)} linhas após filtro.")

            bases.append(base)

            if job:
                from web.jobs import set_progress
                set_progress(job, atual, total + 1)

    if not bases:
        raise ValueError("Nenhuma base gerada.")

    if not volumes:
        raise ValueError(
            "Nenhuma base de volume OP930 foi gerada."
        )

    log("Consolidando bases...")
    stage("consolidacao")

    # ---------------------------------------------------------
    # VOLUME TOTAL DE CTRCs
    # ---------------------------------------------------------

    base_volume = pd.concat(
        volumes,
        ignore_index=True,
    )

    log(
        "Base de volume OP930 consolidada: "
        f"{len(base_volume)} registros brutos."
    )

    if "CTRC" not in base_volume.columns:
        raise ValueError(
            "Coluna CTRC não encontrada na base de volume OP930."
        )

    # Normaliza CTRC
    base_volume["CTRC"] = (
        base_volume["CTRC"]
        .fillna("")
        .astype(str)
        .str.strip()
    )

    # Remove CTRCs vazios / inválidos
    base_volume = base_volume[
        base_volume["CTRC"].ne("")
        & base_volume["CTRC"].str.lower().ne("nan")
    ].copy()

    # ---------------------------------------------------------
    # IMPORTANTE:
    # Para o denominador da Taxa por Mil precisamos de CTRCs
    # únicos, e não de todas as linhas de ocorrência da OP930.
    # ---------------------------------------------------------

    base_volume = (
        base_volume
        .drop_duplicates(
            subset=["CTRC"],
            keep="first",
        )
        .reset_index(drop=True)
    )

    log(
        "Base de volume OP930 reduzida para "
        f"{len(base_volume)} CTRCs únicos."
    )

    # A lista original pode conter centenas de milhares de linhas.
    # Não precisamos mais dela daqui para frente.
    del volumes
    gc.collect()

    log(
        "Memória das bases brutas de volume liberada."
    )

    volume_dir = (
        output_dir
        / "op930"
        / "volume"
    )

    volume_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    arquivo_volume = (
        volume_dir
        / "volume_ctrcs_op930.xlsx"
    )

    log(
        "Salvando base de volume OP930 "
        f"com {len(base_volume)} CTRCs únicos..."
    )

    if resume_volume is None:
        save_table(base_volume, arquivo_volume)
    else:
        shutil.copyfile(resume_volume, arquivo_volume)
    if workspace is not None:
        workspace.record_artifact("volume", arquivo_volume, count=len(base_volume))

    log(
        "Base de volume OP930 gerada: "
        f"{len(base_volume)} registros."
    )

    # ---------------------------------------------------------
    # BASE DE INCIDENTES
    # ---------------------------------------------------------

    base_final = pd.concat(
        bases,
        ignore_index=True,
    )

    quantidade_esperada = len(base_final)

    log(
        "Base consolidada inicial: "
        f"{len(base_final)} registros."
    )

    # ---------------------------------------------------------
    # 1. Salva o consolidado inicial, antes da consulta OP101
    # ---------------------------------------------------------

    output_file = (
        consolidado_dir
        / "incidentes_op930_base.xlsx"
    )

    if resume_audit is None:
        base_final.to_excel(output_file, index=False)
    else:
        shutil.copyfile(resume_audit, output_file)
    if workspace is not None:
        workspace.record_artifact("base", output_file, count=quantidade_esperada)

    log(
        f"Base consolidada inicial gerada: "
        f"{output_file.name}"
    )

    # ---------------------------------------------------------
    # 2. Enriquece a base consultando a OP101
    # ---------------------------------------------------------
    log("Iniciando enriquecimento pela OP101...")
    stage("op101")

    check_cancel = getattr(getattr(job, "context", None), "raise_if_cancelled", lambda: None)
    op101_history = OP101History(client, check_cancel=check_cancel)

    total_progresso = total + 2 * quantidade_esperada + 1

    def progresso_op101(processados, _quantidade):
        if job:
            from web.jobs import set_progress
            set_progress(job, total + processados, total_progresso)

    if resume_enriched is not None:
        base_enriquecida = pd.read_excel(resume_enriched, sheet_name=0)
        if (len(base_enriquecida) != quantidade_esperada or "CTRC" not in base_enriquecida
                or "STATUS_OP101" not in base_enriquecida
                or base_enriquecida["CTRC"].isna().any()
                or base_enriquecida["CTRC"].astype(str).tolist() != base_final["CTRC"].astype(str).tolist()):
            raise ValueError("Resultado OP101 do workspace não corresponde à extração íntegra.")
        log("Resultado OP101 verificado; retomando download XML.")
    else:
        base_enriquecida = enriquecer_base_com_op101(
            df=base_final, op101=op101_history, job=job, log_func=log_func,
            checkpoint=checkpoint, progress=progresso_op101, check_cancel=check_cancel,
        )
    metricas_op101 = base_enriquecida.attrs.get("op101_metricas")
    if metricas_op101:
        log("OP101 registros={registros} CTRCs={ctrcs_unicos} consultas_logicas={consultas} "
            "cache_hits={cache_hits} checkpoints={checkpoint_hits} retries={retries}".format(**metricas_op101))
        if hasattr(op101_history, "http_attempts"):
            log(f"OP101 tentativas_http={op101_history.http_attempts} "
                f"retries_http={op101_history.http_retries}")

    validar_quantidade_linhas(
        etapa="OP101",
        quantidade_esperada=quantidade_esperada,
        quantidade_obtida=len(base_enriquecida),
        log=log,
    )

    pendentes = int((base_enriquecida["STATUS_OP101"] != "OK").sum())
    interrompida = base_enriquecida.attrs.get("op101_interrompida", False)
    if workspace is not None and not interrompida and not pendentes and resume_enriched is None:
        enriched_path = consolidado_dir / "incidentes_op930_op101.xlsx"
        base_enriquecida.to_excel(enriched_path, index=False)
        workspace.record_artifact("op101", enriched_path, count=quantidade_esperada)
    parcial = bool(pendentes or falhas_extracao)
    if parcial:
        resumo = f"{pendentes} registro(s) OP101 pendente(s) e {len(falhas_extracao)} falha(s) de extração OP930."
        log(f"Relatório parcial: {resumo} Publicação no dashboard suspensa.")
        if job is not None:
            job.op930_partial = True
            job.error = f"Relatório parcial. {resumo}"
    else:
        log("Enriquecimento OP101 finalizado.")

    if interrompida:
        if job is not None:
            job.op930_recoverable = not falhas_extracao
        arquivo_parcial = consolidado_dir / "incidentes_op930_parcial.xlsx"
        base_enriquecida.to_excel(arquivo_parcial, index=False)
        if publicar is not None:
            publicar(arquivo_parcial, arquivo_volume)
        return arquivo_parcial

    base_enriquecida = preparar_base_analitica(
        base_enriquecida
    )

    log("Preparando colunas analíticas para dashboard...")

    validar_quantidade_linhas(
        etapa="ANALYTICS",
        quantidade_esperada=quantidade_esperada,
        quantidade_obtida=len(base_enriquecida),
        log=log,
    )

    log("Colunas analíticas preparadas.")

    log("Iniciando download dos XMLs vinculados aos CTRCs...")
    stage("xml_download")

    def progresso_xml(processados):
        if job:
            set_progress(job, total + quantidade_esperada + processados, total_progresso)

    base_enriquecida = baixar_xmls_cte(
        df=base_enriquecida,
        client=client,
        output_dir=output_dir / "op930" / "xml",
        job=job,
        log_func=log_func,
        apenas_debitos=False,
        progress=progresso_xml,
        check_cancel=check_cancel,
        checkpoint=xml_checkpoint,
    )
    metricas_xml = base_enriquecida.attrs.get("xml_metricas")
    if metricas_xml:
        log("XML registros={registros} downloads_logicos={downloads} cache_hits={cache_hits} "
            "checkpoints={checkpoint_hits} tentativas_http={tentativas_http}".format(**metricas_xml))
    download_xml_interrompido = bool(base_enriquecida.attrs.get("xml_download_interrompido", False))

    validar_quantidade_linhas(
        etapa="DOWNLOAD_XML",
        quantidade_esperada=quantidade_esperada,
        quantidade_obtida=len(base_enriquecida),
        log=log,
    )

    log("Download dos XMLs finalizado.")

    log("Iniciando leitura dos XMLs dos CT-es...")
    stage("xml_leitura")

    base_enriquecida = enriquecer_base_com_xml_cte(
        df=base_enriquecida,
        job=job,
        log_func=log_func,
    )

    validar_quantidade_linhas(
        etapa="PARSER_XML",
        quantidade_esperada=quantidade_esperada,
        quantidade_obtida=len(base_enriquecida),
        log=log,
    )
    validar_identidade_origem_disponivel(
        original=base_final, atual=base_enriquecida, etapa="PARSER_XML", log=log,
    )

    from operations.incidentes.xml_coverage import (
        PENDING, UNAVAILABLE, download_pendencies_are_publishable, with_xml_coverage,
    )

    base_enriquecida, cobertura_xml = with_xml_coverage(base_enriquecida)
    log("Cobertura XML: " + ", ".join(f"{chave}={valor}" for chave, valor in sorted(cobertura_xml.items())))
    if job is not None:
        job.op930_xml_coverage = cobertura_xml
    falhas_xml = base_enriquecida["COBERTURA_XML"].isin(PENDING)
    pendencias_xml = int(falhas_xml.sum())
    ausencias_xml = cobertura_xml.get(UNAVAILABLE, 0)
    if ausencias_xml:
        log(f"{ausencias_xml} XML(s) comprovadamente indisponível(is) no SSW; dados financeiros do XML permanecem desconhecidos.")
    xml_publicavel = download_pendencies_are_publishable(
        base_enriquecida, finished=not download_xml_interrompido,
    )
    if pendencias_xml and xml_publicavel and not parcial:
        aviso = (f"Concluído com pendências: {pendencias_xml} linha(s) sem XML; "
                 "valores financeiros dessas linhas são desconhecidos.")
        log(aviso)
        if job is not None:
            job.op930_pending = pendencias_xml
            job.error = aviso
    elif pendencias_xml or download_xml_interrompido or not xml_publicavel:
        parcial = True
        aviso = (f"Relatório parcial. {pendencias_xml} linha(s) com XML pendente; "
                 "download interrompido ou falha estrutural de XML.")
        log(aviso)
        if job is not None:
            job.op930_partial = True
            job.error = aviso
    if falhas_xml.any():
        if xml_checkpoint is not None:
            for _, linha in base_enriquecida.loc[falhas_xml].iterrows():
                try:
                    xml_checkpoint.discard(str(linha.get("CTRC", "")).strip(),
                                           str(linha.get("SEQUENCIAL_CTRC", "")).strip())
                except OSError as exc:
                    from modules.local_agent.executor import log_failure
                    log_failure("xml_checkpoint_invalidacao", exc, job_id=getattr(job, "agent_job_id", None))

    log("Leitura dos XMLs dos CT-es finalizada.")

    # ---------------------------------------------------------
    # 3. Cria diretórios de auditoria e base final
    # ---------------------------------------------------------
    auditoria_dir = (
        output_dir
        / "op930"
        / "auditoria"
    )

    final_dir = (
        output_dir
        / "op930"
        / "final"
    )

    auditoria_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    final_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    # ---------------------------------------------------------
    # 4. Salva todos os registros enriquecidos para auditoria
    # ---------------------------------------------------------
    arquivo_auditoria = (
        auditoria_dir
        / ("incidentes_op930_parcial.xlsx" if parcial else "incidentes_op930_auditoria.xlsx")
    )

    exportar_incidentes(
        df=base_enriquecida,
        caminho_saida=arquivo_auditoria,
    )
    stage("auditoria")

    log(
        f"Base de auditoria gerada: "
        f"{arquivo_auditoria.name}"
    )

    # ---------------------------------------------------------
    # 5. Filtra somente débitos efetivamente validados
    # ---------------------------------------------------------
    if "DEBITO_VALIDADO" in base_enriquecida.columns:
        base_debitos = base_enriquecida[
            base_enriquecida["DEBITO_VALIDADO"]
            .astype(str)
            .str.strip()
            .str.upper()
            == "SIM"
        ].copy()
    else:
        base_debitos = (
            base_enriquecida
            .iloc[0:0]
            .copy()
        )

    arquivo_final = (
        final_dir
        / "incidentes_op930_debitos_validos.xlsx"
    )

    base_debitos.to_excel(
        arquivo_final,
        index=False,
    )

    log(
        f"Base final de débitos gerada: "
        f"{len(base_debitos)} registros."
    )

    # ---------------------------------------------------------
    # Sprint 3.4 - Finalizacao integrada e auditavel
    # ---------------------------------------------------------

    if publicar is not None:
        stage("preparacao_publicacao")
        publicar(arquivo_auditoria, arquivo_volume)
        if not parcial and job:
            set_progress(job, total_progresso, total_progresso)
        return arquivo_auditoria

    if parcial:
        return arquivo_auditoria

    resultado_publicacao = publicar_incidentes(
        arquivo_auditoria=arquivo_auditoria,
        arquivo_volume=arquivo_volume,
        importar_mysql=importar_mysql,
        total=total,
        extraidos=extraidos,
        sem_dados=sem_dados,
        falhas_extracao=falhas_extracao,
        log=log,
    )

    log(
        "Resultado final da publicacao: "
        f"{resultado_publicacao}"
    )

    if job:
        set_progress(job, total_progresso, total_progresso)

    return arquivo_auditoria


def publicar_incidentes(*, log, **dados):
    from modules.incidentes.persistence import importar_auditoria

    return finalizar_publicacao_incidentes(
        importar_auditoria=importar_auditoria,
        importar_snapshot_validado=importar_snapshot_validado,
        incident_publisher_factory=IncidentPublisher,
        volume_publisher_factory=VolumePublisher,
        log=log,
        **dados,
    )
