from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from modules.incidentes.filters import (
    aplicar_filtro_lista,
    aplicar_filtro_periodo,
    aplicar_filtros_dashboard,
    aplicar_filtros_volume,
    encontrar_coluna_logica,
    filtros_estao_ativos,
    gerar_todas_opcoes_filtro,
    normalizar_colunas,
    normalizar_valor_filtro,
    serie_data,
    serie_texto,
)
from operations.incidentes.analytics import (
    gerar_tipos_operacao,
)
from operations.op930.parser import OCORRENCIAS_INTERESSE
from modules.incidentes.repository import (
    IncidentesRepository,
)
from modules.incidentes.schemas import (
    AttentionRecord,
    ChartData,
    ChartSeries,
    DashboardCharts,
    DashboardFilterOptions,
    DashboardFilters,
    DashboardKPIs,
    DashboardMeta,
    DashboardResponse,
    DebitRuleRow,
)
from modules.incidentes.serializers import (
    dataframe_para_registros,
)


REGISTRO_REGRA_CAMPOS = (
    "ctrc",
    "numero_nota",
    "data_inclusao_ctrc",
    "data_ocorrencia",
    "grupo_cliente",
    "cliente",
    "unidade",
    "tipo_operacao",
    "codigo_ocorrencia",
    "status_debito",
    "regra_debito",
    "produto",
    "valor_carga",
)


class IncidentesService:
    def __init__(
        self,
        repository: Optional[
            IncidentesRepository
        ] = None,
    ):
        self.repository = (
            repository
            or IncidentesRepository()
        )

    # --------------------------------------------------
    # Dashboard principal
    # --------------------------------------------------

    def dashboard(
        self,
        filtros: Optional[
            DashboardFilters
        ] = None,
    ) -> DashboardResponse:
        filtros = filtros or DashboardFilters()

        snapshot = self.repository.snapshot_atual()

        if snapshot is None:
            raise FileNotFoundError(
                "Nenhum snapshot disponível "
                "para o dashboard."
            )

        auditoria_original = self.repository.auditoria()
        candidatos_ativos = self._candidatos_operacionais(auditoria_original)
        auditoria_filtrada = aplicar_filtros_dashboard(candidatos_ativos, filtros)
        auditoria = self._visao_operacional(auditoria_filtrada)

        volume_original = (
            self.repository.carregar_volume()
        )

        volume = aplicar_filtros_volume(
            volume_original,
            filtros,
        )

        opcoes = gerar_todas_opcoes_filtro(self._visao_operacional(candidatos_ativos))
        debitos_oc11 = self._selecionar_debitos_oc11(auditoria_filtrada)
        filtros_indice = filtros.model_copy(update={"data_inicial": None, "data_final": None})
        base_indice = self._visao_operacional(
            aplicar_filtros_dashboard(candidatos_ativos, filtros_indice)
        )
        volume_kpis = self._indicadores_volume_op930(
            base_indice, volume_original, filtros
        )

        return DashboardResponse(
            success=True,
            message="Dashboard carregado com sucesso.",
            meta=DashboardMeta(
                generated_at=datetime.now(),
                source_updated_at=datetime.fromtimestamp(
                    snapshot.atualizado_em
                ),
                total_before_filters=len(self._visao_operacional(candidatos_ativos)),
                total_after_filters=len(
                    auditoria
                ),
                filters_applied=(
                    filtros_estao_ativos(
                        filtros
                    )
                ),
                source_name=snapshot.nome,
            ),
            applied_filters=filtros,
            filter_options=(
                DashboardFilterOptions(
                    **opcoes
                )
            ),
            kpis=self._gerar_kpis(
                auditoria, volume_kpis, financial_rows=auditoria_filtrada
            ),
            charts=self._gerar_graficos(
                auditoria,
                volume,
                filtros,
            ),
            rules=self._gerar_regras(
                auditoria
            ),
            attention_records=(
                self._gerar_registros_atencao(
                    auditoria
                )
            ),
            confirmed_debits_oc11=self._gerar_registros_atencao(
                debitos_oc11, limite=None, filtrar_pendencias=False
            ),
            confirmed_debits_oc11_total=len(debitos_oc11),
            confirmed_debits_oc11_valor_carga=self._valor_cargas_oc11(debitos_oc11),
        )

    @staticmethod
    def _candidatos_operacionais(df: pd.DataFrame) -> pd.DataFrame:
        base = normalizar_colunas(df)
        if "STATUS_OP101" not in base or "OC_ULTIMA_OP101" not in base or "CTRC" not in base:
            return base  # Snapshot legado sem confirmação OP101: preserva a visão anterior.
        code = (base["OC_ULTIMA_OP101"].fillna("").astype(str).str.strip()
                .str.replace(r"\.0$", "", regex=True).str.lstrip("0"))
        code = code.replace("", "0")
        base["OC_ATUAL_OP101"] = code
        confirmed = base["STATUS_OP101"].astype(str).str.upper().eq("OK")
        same_code = code.groupby(base["CTRC"].astype(str)).transform("nunique").eq(1)
        active = confirmed & same_code & code.isin(OCORRENCIAS_INTERESSE)
        return base.loc[active].copy()

    @staticmethod
    def _visao_operacional(df: pd.DataFrame) -> pd.DataFrame:
        base = normalizar_colunas(df)
        if "OC_ATUAL_OP101" not in base or "CTRC" not in base:
            return base
        original = base.get("_OC_NORMALIZADA", base.get("COD_OCOR", pd.Series("", index=base.index)))
        matching = original.fillna("").astype(str).str.replace(r"\.0$", "", regex=True).str.lstrip("0").eq(
            base["OC_ATUAL_OP101"]
        )
        base = base.assign(_CORRESPONDE_ATUAL=matching).sort_values(
            "_CORRESPONDE_ATUAL", ascending=False, kind="stable"
        ).drop_duplicates("CTRC", keep="first").drop(columns="_CORRESPONDE_ATUAL")
        base["COD_OCOR"] = base["OC_ATUAL_OP101"]
        base["AN_CODIGO_OCORRENCIA"] = base["OC_ATUAL_OP101"]
        descricao = base.get("DESCRICAO_OC_ATUAL_OP101", pd.Series("", index=base.index)).fillna("").astype(str)
        for ordem in range(1, 6):
            codigo = f"OP101_OC_{ordem}_CODIGO"
            texto = f"OP101_OC_{ordem}_DESCRICAO"
            if codigo in base and texto in base:
                code = (base[codigo].fillna("").astype(str).str.replace(r"\.0$", "", regex=True)
                        .str.lstrip("0"))
                fill = descricao.eq("") & code.eq(base["OC_ATUAL_OP101"])
                descricao.loc[fill] = base.loc[fill, texto].fillna("").astype(str)
        base["AN_DESCRICAO_OCORRENCIA"] = descricao
        return base.reset_index(drop=True)

    # --------------------------------------------------
    # KPIs
    # --------------------------------------------------

    def _gerar_kpis(
        self,
        df: pd.DataFrame,
        volume_kpis: tuple[Optional[int], Optional[float]] = (None, None),
        *, financial_rows: Optional[pd.DataFrame] = None,
    ) -> DashboardKPIs:
        base = normalizar_colunas(df)

        total_registros = len(base)

        coluna_ctrc = self._encontrar_coluna(
            base,
            [
                "CTRC",
                "NUMERO_CTRC",
                "NUM_CTRC",
                "CONHECIMENTO",
            ],
        )

        coluna_valor = self._encontrar_coluna(
            base,
            [
                "VALOR_CARGA_CTE",
                "VALOR_CARGA",
                "VALOR_TOTAL_CARGA",
            ],
        )

        coluna_cliente = (
            encontrar_coluna_logica(
                base,
                "cliente",
            )
        )

        coluna_grupo = (
            encontrar_coluna_logica(
                base,
                "grupo_cliente",
            )
        )

        coluna_unidade = (
            encontrar_coluna_logica(
                base,
                "unidade",
            )
        )

        coluna_produto = (
            encontrar_coluna_logica(
                base,
                "produto",
            )
        )

        coluna_status = (
            encontrar_coluna_logica(
                base,
                "status_debito",
            )
        )

        coluna_xml = self._encontrar_coluna(
            base,
            [
                "STATUS_XML",
                "XML_STATUS",
                "STATUS_CTE_XML",
            ],
        )

        total_ctrcs = self._nunique(
            base,
            coluna_ctrc,
        )

        financial_base = normalizar_colunas(financial_rows) if financial_rows is not None else base
        financial_column = self._encontrar_coluna(financial_base, [
            "VALOR_CARGA_CTE", "VALOR_CARGA", "VALOR_TOTAL_CARGA"
        ])
        valores_carga = (
            self._serie_numerica(financial_base[financial_column], preserve_missing=True)
            if financial_column is not None else pd.Series(dtype=float)
        )
        valor_carga_parcial = bool(valores_carga.isna().any())
        if "OC_ATUAL_OP101" in financial_base and "CTRC" in financial_base:
            ids_carga = serie_texto(financial_base, "CTRC")
            valores_por_ctrc = pd.DataFrame({"CTRC": ids_carga, "VALOR": valores_carga})
            valores_por_ctrc = valores_por_ctrc.loc[ids_carga.ne("")]
            grupos_carga = valores_por_ctrc.groupby("CTRC")["VALOR"]
            conflitos = grupos_carga.nunique(dropna=True).gt(1)
            conhecidos = grupos_carga.first().loc[~conflitos]
            valor_carga_parcial = bool(valor_carga_parcial or conflitos.any() or ids_carga.eq("").any())
            valor_total_carga = (
                round(float(conhecidos.sum()), 2) if conhecidos.notna().any() else None
            )
        else:
            valor_total_carga = (
                round(float(valores_carga.sum()), 2)
                if valores_carga.notna().any() else None
            )
        cobertura = base.get("COBERTURA_XML")
        xml_indisponivel = int(cobertura.astype(str).eq("INDISPONIVEL_COMPROVADO").sum()) if cobertura is not None else 0
        xml_pendente = int(cobertura.astype(str).isin({
            "FALHA_TEMPORARIA", "FALHA_PROCESSAMENTO", "CAUSA_DESCONHECIDA",
        }).sum()) if cobertura is not None else 0

        contagem_status = (
            self._contar_valores(
                base,
                coluna_status,
            )
        )

        total_debitos = self._buscar_contagem(
            contagem_status,
            "DEBITO",
        )

        total_nao_debitos = (
            self._buscar_contagem(
                contagem_status,
                "NAO_DEBITO",
                "NÃO DÉBITO",
                "NAO DEBITO",
            )
        )

        total_pendentes = (
            self._buscar_contagem(
                contagem_status,
                "PENDENTE",
            )
        )

        total_sem_historico = (
            self._buscar_contagem(
                contagem_status,
                "SEM_HISTORICO",
                "SEM HISTÓRICO",
                "SEM HISTORICO",
            )
        )

        contagem_xml = self._contar_valores(
            base,
            coluna_xml,
        )

        xml_ok = self._buscar_contagem(
            contagem_xml,
            "OK",
            "SUCESSO",
            "PROCESSADO",
        )

        xml_com_erro = sum(
            quantidade
            for status, quantidade
            in contagem_xml.items()
            if status not in {
                "",
                "OK",
                "SUCESSO",
                "PROCESSADO",
            }
        )

        percentual_debitos = (
            round(
                (
                    total_debitos
                    / total_registros
                    * 100
                ),
                2,
            )
            if total_registros
            else 0.0
        )

        percentual_pendentes = (
            round(
                (
                    total_pendentes
                    / total_registros
                    * 100
                ),
                2,
            )
            if total_registros
            else 0.0
        )

        return DashboardKPIs(
            total_ctrcs=total_ctrcs,
            total_ctrcs_volume_op930=volume_kpis[0],
            indice_incidencia_op930=volume_kpis[1],
            total_registros=total_registros,
            valor_total_carga=valor_total_carga,
            valor_total_carga_parcial=valor_carga_parcial or bool(xml_indisponivel or xml_pendente),
            xml_indisponivel_comprovado=xml_indisponivel,
            xml_pendente=xml_pendente,
            total_debitos=total_debitos,
            total_nao_debitos=(
                total_nao_debitos
            ),
            total_pendentes=total_pendentes,
            total_sem_historico=(
                total_sem_historico
            ),
            clientes_distintos=self._nunique(
                base,
                coluna_cliente,
            ),
            grupos_clientes_distintos=(
                self._nunique(
                    base,
                    coluna_grupo,
                )
            ),
            unidades_distintas=self._nunique(
                base,
                coluna_unidade,
            ),
            produtos_distintos=self._nunique(
                base,
                coluna_produto,
            ),
            xml_ok=xml_ok,
            xml_com_erro=xml_com_erro,
            percentual_debitos=(
                percentual_debitos
            ),
            percentual_pendentes=(
                percentual_pendentes
            ),
        )

    def _indicadores_volume_op930(
        self, incidentes: pd.DataFrame, volume: pd.DataFrame, filtros: DashboardFilters
    ) -> tuple[Optional[int], Optional[float]]:
        """Compara apenas o universo bruto OP930 com período e escopo equivalentes."""
        if volume.empty:
            return None, None
        base_incidentes = normalizar_colunas(incidentes)
        base_volume = normalizar_colunas(volume)
        ctrc_incidentes = self._encontrar_coluna(
            base_incidentes, ["CTRC", "AN_CTRC", "NUMERO_CTRC", "NUM_CTRC", "CONHECIMENTO"]
        )
        ctrc_volume = self._encontrar_coluna(
            base_volume, ["CTRC", "NUMERO_CTRC", "NUM_CTRC", "CONHECIMENTO"]
        )
        if ctrc_incidentes is None or ctrc_volume is None:
            return None, None
        if filtros.data_inicial or filtros.data_final:
            data_incidentes = self._encontrar_coluna(
                base_incidentes, ["EMISSAO_CTRC", "DATA_EMISSAO_CTRC"]
            )
            data_volume = self._encontrar_coluna(
                base_volume, ["EMISSAO_CTRC", "DATA_EMISSAO_CTRC"]
            )
            if data_incidentes is None or data_volume is None:
                return None, None
            base_incidentes = aplicar_filtro_periodo(
                base_incidentes, data_incidentes, filtros.data_inicial, filtros.data_final
            )
            base_volume = aplicar_filtro_periodo(
                base_volume, data_volume, filtros.data_inicial, filtros.data_final
            )
        for nome, valores in (
            ("grupo_cliente", filtros.grupos_clientes),
            ("cliente", filtros.clientes),
            ("unidade", filtros.unidades),
            ("produto", filtros.produtos),
        ):
            if valores:
                coluna_incidentes = encontrar_coluna_logica(base_incidentes, nome)
                coluna_volume = encontrar_coluna_logica(base_volume, nome)
                if coluna_incidentes is None or coluna_volume is None:
                    return None, None
                base_incidentes = aplicar_filtro_lista(base_incidentes, coluna_incidentes, valores)
                base_volume = aplicar_filtro_lista(base_volume, coluna_volume, valores)
        def ids(base: pd.DataFrame, coluna: str) -> Optional[set[str]]:
            values = serie_texto(base, coluna)
            if values.eq("").any() or values.str.casefold().isin({"nan", "none"}).any():
                return None
            return set(values)
        universo = ids(base_volume, ctrc_volume)
        afetados = ids(base_incidentes, ctrc_incidentes)
        if not universo or afetados is None or not afetados.issubset(universo):
            return None, None
        return len(universo), round(len(afetados) / len(universo) * 100, 2)

    def _selecionar_debitos_oc11(self, df: pd.DataFrame) -> pd.DataFrame:
        base = normalizar_colunas(df)
        ocorrencia = self._encontrar_coluna(base, ["COD_OCOR", "COD_OCORRENCIA", "CODIGO_OCORRENCIA"])
        status = encontrar_coluna_logica(base, "status_debito")
        regra = encontrar_coluna_logica(base, "regra_debito")
        if any(coluna is None for coluna in (ocorrencia, status, regra)):
            return base.iloc[0:0].copy()
        codigo = serie_texto(base, ocorrencia).str.replace(r"\.0$", "", regex=True).str.lstrip("0")
        confirmado = serie_texto(base, status).map(normalizar_valor_filtro).eq("debito")
        regra_confirmada = serie_texto(base, regra).map(normalizar_valor_filtro).eq(
            "codigo_debito_confirmado"
        )
        return base.loc[codigo.eq("11") & confirmado & regra_confirmada].copy()

    def _valor_cargas_oc11(self, df: pd.DataFrame) -> Optional[float]:
        if df.empty:
            return 0.0
        if "COBERTURA_XML" in df and not df["COBERTURA_XML"].eq("PROCESSADO").all():
            return None
        ctrc = self._encontrar_coluna(df, ["CTRC", "NUMERO_CTRC", "NUM_CTRC"])
        valor = self._encontrar_coluna(df, ["VALOR_CARGA_CTE", "VALOR_CARGA", "VALOR_TOTAL_CARGA"])
        if ctrc is None or valor is None:
            return None
        ids = serie_texto(df, ctrc)
        if ids.eq("").any():
            return None
        cargas = pd.DataFrame({"CTRC": ids, "VALOR": self._serie_numerica(df[valor])})
        if cargas.groupby("CTRC")["VALOR"].nunique().gt(1).any():
            return None
        return round(float(cargas.drop_duplicates("CTRC")["VALOR"].sum()), 2)

    # --------------------------------------------------
    # Gráficos
    # --------------------------------------------------

    def _gerar_graficos(
        self,
        df: pd.DataFrame,
        volume: pd.DataFrame,
        filtros: DashboardFilters,
    ) -> DashboardCharts:
        return DashboardCharts(
            evolucao_diaria=(
                self._grafico_evolucao_diaria(
                    df
                )
            ),
            evolucao_mensal=(
                self._grafico_evolucao_mensal(
                    df
                )
            ),
            status_debitos=(
                self._grafico_status_debitos(
                    df
                )
            ),
            ranking_ocorrencias=(
                self._grafico_ranking(
                    df,
                    nome_logico=(
                        "codigo_ocorrencia"
                    ),
                    titulo=(
                        "Ranking de ocorrências"
                    ),
                    categoria="ocorrencia",
                    limite=10,
                )
            ),
            taxa_por_mil=(
                self._grafico_taxa_por_mil(
                    df,
                    volume,
                    filtros,
                )
            ),
            ranking_grupos_clientes=(
                self._grafico_ranking(
                    df,
                    nome_logico=(
                        "grupo_cliente"
                    ),
                    titulo=(
                        "Ranking de grupos "
                        "de clientes"
                    ),
                    categoria="grupo_cliente",
                    limite=10,
                )
            ),
            ranking_clientes=(
                self._grafico_ranking(
                    df,
                    nome_logico="cliente",
                    titulo=(
                        "Ranking de clientes"
                    ),
                    categoria="cliente",
                    limite=10,
                )
            ),
            ranking_unidades=(
                self._grafico_ranking(
                    df,
                    nome_logico="unidade",
                    titulo=(
                        "Ranking de unidades"
                    ),
                    categoria="unidade",
                    limite=10,
                )
            ),
            ranking_produtos=(
                self._grafico_ranking(
                    df,
                    nome_logico="produto",
                    titulo=(
                        "Ranking de produtos"
                    ),
                    categoria="produto",
                    limite=10,
                )
            ),
            tipos_operacao=(
                self._grafico_tipos_operacao(df)
            ),
        )

    def _grafico_tipos_operacao(
        self,
        df: pd.DataFrame,
    ) -> ChartData:
        analise = gerar_tipos_operacao(df)

        rows = []

        for _, linha in analise.iterrows():
            rows.append(
                {
                    "tipo_operacao": str(
                        linha["TIPO_OPERACAO"]
                    ),
                    "quantidade": int(
                        linha["QUANTIDADE"]
                    ),
                    "percentual": float(
                        linha["PERCENTUAL"]
                    ),
                }
            )

        return ChartData(
            title="Natureza da operação",
            category_key="tipo_operacao",
            series=[
                ChartSeries(
                    key="quantidade",
                    label="CTRCs",
                )
            ],
            rows=rows,
        )

    def _grafico_taxa_por_mil(
        self,
        incidentes: pd.DataFrame,
        volume: pd.DataFrame,
        filtros: DashboardFilters,
    ) -> ChartData:
        base_incidentes = normalizar_colunas(
            incidentes
        )

        base_volume = normalizar_colunas(
            volume
        )

        coluna_ctrc_incidente = (
            self._encontrar_coluna(
                base_incidentes,
                [
                    "CTRC",
                    "AN_CTRC",
                    "NUMERO_CTRC",
                    "NUM_CTRC",
                    "CONHECIMENTO",
                ],
            )
        )

        coluna_ocorrencia = (
            encontrar_coluna_logica(
                base_incidentes,
                "codigo_ocorrencia",
            )
        )

        coluna_ctrc_volume = (
            self._encontrar_coluna(
                base_volume,
                [
                    "CTRC",
                    "NUMERO_CTRC",
                    "NUM_CTRC",
                    "CONHECIMENTO",
                ],
            )
        )

        if (
            base_incidentes.empty
            or base_volume.empty
            or coluna_ctrc_incidente is None
            or coluna_ocorrencia is None
            or coluna_ctrc_volume is None
        ):
            return ChartData(
                title="Taxa por Mil",
                category_key="ocorrencia",
                series=[
                    ChartSeries(
                        key="taxa_por_mil",
                        label="Taxa por mil",
                    )
                ],
                rows=[],
            )

        # --------------------------------------------------
        # Denominador
        # --------------------------------------------------

        ctrcs_volume = (
            serie_texto(
                base_volume,
                coluna_ctrc_volume,
            )
        )

        ctrcs_volume = ctrcs_volume[
            ctrcs_volume.ne("")
            & ctrcs_volume.str.lower().ne("nan")
            & ctrcs_volume.str.lower().ne("none")
        ]

        total_ctrcs_emitidos = int(
            ctrcs_volume.nunique()
        )

        if total_ctrcs_emitidos <= 0:
            return ChartData(
                title="Taxa por Mil",
                category_key="ocorrencia",
                series=[
                    ChartSeries(
                        key="taxa_por_mil",
                        label="Taxa por mil",
                    )
                ],
                rows=[],
            )

        # --------------------------------------------------
        # Numerador
        # --------------------------------------------------

        temporaria = pd.DataFrame(
            {
                "CTRC": serie_texto(
                    base_incidentes,
                    coluna_ctrc_incidente,
                ),
                "OCORRENCIA": serie_texto(
                    base_incidentes,
                    coluna_ocorrencia,
                ),
            }
        )

        temporaria = temporaria[
            temporaria["CTRC"].ne("")
            & temporaria["OCORRENCIA"].ne("")
        ].copy()

        # Um mesmo CTRC conta uma única vez
        # dentro de cada ocorrência.
        temporaria = (
            temporaria.drop_duplicates(
                subset=[
                    "CTRC",
                    "OCORRENCIA",
                ]
            )
        )

        agrupado = (
            temporaria
            .groupby(
                "OCORRENCIA",
                dropna=False,
            )
            .agg(
                QUANTIDADE=(
                    "CTRC",
                    "nunique",
                )
            )
            .reset_index()
        )

        agrupado["TAXA_POR_MIL"] = (
            agrupado["QUANTIDADE"]
            / total_ctrcs_emitidos
            * 1000
        )

        agrupado = (
            agrupado
            .sort_values(
                by=[
                    "TAXA_POR_MIL",
                    "QUANTIDADE",
                ],
                ascending=[
                    False,
                    False,
                ],
            )
            .head(10)
        )

        rows = []

        for _, linha in agrupado.iterrows():
            rows.append(
                {
                    "ocorrencia": str(
                        linha["OCORRENCIA"]
                    ),
                    "quantidade": int(
                        linha["QUANTIDADE"]
                    ),
                    "taxa_por_mil": round(
                        float(
                            linha[
                                "TAXA_POR_MIL"
                            ]
                        ),
                        2,
                    ),
                    "total_ctrcs_emitidos": (
                        total_ctrcs_emitidos
                    ),
                }
            )

        return ChartData(
            title="Taxa por Mil",
            category_key="ocorrencia",
            series=[
                ChartSeries(
                    key="taxa_por_mil",
                    label="Taxa por mil",
                )
            ],
            rows=rows,
        )

    def _grafico_status_debitos(
        self,
        df: pd.DataFrame,
    ) -> ChartData:
        base = normalizar_colunas(df)

        coluna = encontrar_coluna_logica(
            base,
            "status_debito",
        )

        rows = self._ranking_coluna(
            base,
            coluna,
            categoria="status",
            limite=None,
        )

        return ChartData(
            title="Status dos débitos",
            category_key="status",
            series=[
                ChartSeries(
                    key="quantidade",
                    label="Quantidade",
                )
            ],
            rows=rows,
        )

    def _grafico_ranking(
        self,
        df: pd.DataFrame,
        nome_logico: str,
        titulo: str,
        categoria: str,
        limite: Optional[int],
    ) -> ChartData:
        base = normalizar_colunas(df)

        coluna = encontrar_coluna_logica(
            base,
            nome_logico,
        )

        rows = self._ranking_coluna(
            base,
            coluna,
            categoria=categoria,
            limite=limite,
        )

        return ChartData(
            title=titulo,
            category_key=categoria,
            series=[
                ChartSeries(
                    key="quantidade",
                    label="Quantidade",
                ),
                ChartSeries(
                    key="percentual",
                    label="Percentual",
                    value_type="percent",
                ),
            ],
            rows=rows,
        )

    def _grafico_evolucao_diaria(
        self,
        df: pd.DataFrame,
    ) -> ChartData:
        return self._grafico_evolucao(
            df=df,
            frequencia="D",
            formato="%d/%m/%Y",
            titulo="Evolução diária",
            categoria="data",
        )

    def _grafico_evolucao_mensal(
        self,
        df: pd.DataFrame,
    ) -> ChartData:
        return self._grafico_evolucao(
            df=df,
            frequencia="ME",
            formato="%m/%Y",
            titulo="Evolução mensal",
            categoria="mes",
        )

    def _grafico_evolucao(
        self,
        df: pd.DataFrame,
        frequencia: str,
        formato: str,
        titulo: str,
        categoria: str,
    ) -> ChartData:
        base = normalizar_colunas(df)

        coluna_data = (
            encontrar_coluna_logica(
                base,
                "data",
            )
        )

        if coluna_data is None:
            rows: List[Dict[str, Any]] = []
        else:
            datas = serie_data(
                base,
                coluna_data,
            )

            validos = datas.dropna()

            if validos.empty:
                rows = []
            else:
                agrupamento = (
                    validos
                    .dt.to_period(
                        "D"
                        if frequencia == "D"
                        else "M"
                    )
                    .value_counts()
                    .sort_index()
                )

                rows = []

                for periodo, quantidade in (
                    agrupamento.items()
                ):
                    timestamp = (
                        periodo.to_timestamp()
                    )

                    rows.append(
                        {
                            categoria: (
                                timestamp.strftime(
                                    formato
                                )
                            ),
                            "quantidade": int(
                                quantidade
                            ),
                        }
                    )

        return ChartData(
            title=titulo,
            category_key=categoria,
            series=[
                ChartSeries(
                    key="quantidade",
                    label="Quantidade",
                )
            ],
            rows=rows,
        )


    def consultar_registros_regra(
        self,
        regra: str,
        filtros: DashboardFilters,
        pagina: int = 1,
        limite: int = 25,
        busca: str = "",
    ) -> dict:
        if not regra.strip():
            raise ValueError("Informe a regra.")

        if pagina < 1 or not 1 <= limite <= 100:
            raise ValueError("Paginação inválida.")

        base = aplicar_filtros_dashboard(
            self.repository.auditoria(),
            filtros,
        )

        base = normalizar_colunas(base)

        coluna_regra = encontrar_coluna_logica(
            base, "regra_debito"
        )

        if coluna_regra is None:
            raise ValueError(
                "Coluna de regra não encontrada."
            )

        base = base.loc[
            serie_texto(base, coluna_regra).eq(regra)
        ].copy()

        # Pesquisa apenas em campos de identificação.
        if busca.strip():
            termos = ["CTRC", "NOTA_FISCAL", "NF"]
            colunas = [
                coluna for coluna in base.columns
                if coluna.upper() in termos
            ]

            if colunas:
                mascara = pd.Series(
                    False, index=base.index
                )

                for coluna in colunas:
                    mascara |= (
                        base[coluna]
                        .fillna("")
                        .astype(str)
                        .str.contains(
                            busca.strip(),
                            case=False,
                            regex=False,
                        )
                    )

                base = base.loc[mascara]

        total = len(base)
        inicio = (pagina - 1) * limite
        fim = inicio + limite

        registros = [
            self._registro_regra_publico(linha)
            for _, linha in base.iloc[inicio:fim].iterrows()
        ]

        return {
            "regra": regra,
            "total": total,
            "pagina": pagina,
            "limite": limite,
            "total_paginas": (
                (total + limite - 1) // limite
            ),
            "registros": registros,
        }

    def _registro_regra_publico(
        self,
        linha: pd.Series,
    ) -> Dict[str, Any]:
        """Projeção fechada usada pelo detalhamento administrativo."""
        return {
            "ctrc": self._valor_linha(
                linha,
                ["CTRC", "NUMERO_CTRC", "NUM_CTRC"],
            ),
            "numero_nota": self._valor_linha(
                linha,
                [
                    "NRO_NOTA_FISCAL",
                    "NUMERO_NOTA_FISCAL",
                    "NUMERO_NOTA",
                    "NOTA_FISCAL",
                    "NF",
                ],
            ),
            "data_inclusao_ctrc": self._data_linha(
                linha,
                [
                    "EMISSAO_CTRC",
                    "DATA_EMISSAO_CTRC",
                    "DATA_INCLUSAO_CTRC",
                    "DATA_CTRC",
                ],
            ),
            "data_ocorrencia": self._data_linha(
                linha,
                [
                    "DATA_OCOR",
                    "DATA_OCORRENCIA",
                    "DIA_INCLUSAO_OCOR",
                    "DATA",
                ],
            ),
            "grupo_cliente": self._valor_logico_linha(
                linha, "grupo_cliente"
            ),
            "cliente": self._valor_logico_linha(
                linha, "cliente"
            ),
            "unidade": self._valor_logico_linha(
                linha, "unidade"
            ),
            "tipo_operacao": self._valor_logico_linha(
                linha, "tipo_operacao"
            ),
            "codigo_ocorrencia": self._valor_logico_linha(
                linha, "codigo_ocorrencia"
            ),
            "status_debito": self._valor_logico_linha(
                linha, "status_debito"
            ),
            "regra_debito": self._valor_logico_linha(
                linha, "regra_debito"
            ),
            "produto": self._valor_logico_linha(
                linha, "produto"
            ),
            "valor_carga": self._numero_linha(
                linha,
                [
                    "VALOR_CARGA_CTE",
                    "VALOR_CARGA",
                    "VALOR_TOTAL_CARGA",
                ],
            ),
        }


    # --------------------------------------------------
    # Regras
    # --------------------------------------------------

    def _gerar_regras(
        self,
        df: pd.DataFrame,
    ) -> List[DebitRuleRow]:
        base = normalizar_colunas(df)

        coluna_regra = (
            encontrar_coluna_logica(
                base,
                "regra_debito",
            )
        )

        coluna_valor = self._encontrar_coluna(
            base,
            [
                "VALOR_CARGA_CTE",
                "VALOR_CARGA",
                "VALOR_TOTAL_CARGA",
            ],
        )

        if coluna_regra is None:
            return []

        regras = serie_texto(
            base,
            coluna_regra,
        )

        base_temporaria = pd.DataFrame(
            {
                "REGRA": regras,
            }
        )

        if coluna_valor is not None:
            base_temporaria["VALOR"] = (
                self._serie_numerica(
                    base[coluna_valor]
                )
            )
            if "COBERTURA_XML" in base:
                base_temporaria["VALOR"] = base_temporaria["VALOR"].where(
                    base["COBERTURA_XML"].eq("PROCESSADO")
                )
        else:
            base_temporaria["VALOR"] = 0.0

        base_temporaria = (
            base_temporaria[
                base_temporaria[
                    "REGRA"
                ].ne("")
            ]
        )

        if base_temporaria.empty:
            return []

        agrupado = (
            base_temporaria
            .groupby(
                "REGRA",
                dropna=False,
            )
            .agg(
                QUANTIDADE=(
                    "REGRA",
                    "size",
                ),
                VALOR_CARGA=(
                    "VALOR",
                    lambda values: values.sum() if values.notna().all() else float("nan"),
                ),
            )
            .reset_index()
            .sort_values(
                by="QUANTIDADE",
                ascending=False,
            )
        )

        total = int(
            agrupado[
                "QUANTIDADE"
            ].sum()
        )

        agrupado["PERCENTUAL"] = (
            agrupado["QUANTIDADE"]
            / total
            * 100
            if total
            else 0
        )

        agrupado[
            "PERCENTUAL_ACUMULADO"
        ] = agrupado[
            "PERCENTUAL"
        ].cumsum()

        retorno: List[DebitRuleRow] = []

        for linha in dataframe_para_registros(
            agrupado
        ):
            regra = str(
                linha.get(
                    "REGRA",
                    "",
                )
            )

            retorno.append(
                DebitRuleRow(
                    regra=regra,
                    descricao=self._descricao_regra(
                        regra
                    ),
                    quantidade=int(
                        linha.get(
                            "QUANTIDADE",
                            0,
                        )
                        or 0
                    ),
                    percentual=round(
                        float(
                            linha.get(
                                "PERCENTUAL",
                                0,
                            )
                            or 0
                        ),
                        2,
                    ),
                    percentual_acumulado=round(
                        float(
                            linha.get(
                                "PERCENTUAL_ACUMULADO",
                                0,
                            )
                            or 0
                        ),
                        2,
                    ),
                    valor_carga=(None if pd.isna(linha.get("VALOR_CARGA")) else
                                 round(float(linha["VALOR_CARGA"]), 2)),
                )
            )

        return retorno

    # --------------------------------------------------
    # Registros de atenção
    # --------------------------------------------------

    def _gerar_registros_atencao(
        self,
        df: pd.DataFrame,
        limite: Optional[int] = 100,
        *,
        filtrar_pendencias: bool = True,
    ) -> List[AttentionRecord]:
        base = normalizar_colunas(df)

        coluna_status = (
            encontrar_coluna_logica(
                base,
                "status_debito",
            )
        )

        if coluna_status is None:
            return []

        status = (
            serie_texto(
                base,
                coluna_status,
            )
            .map(normalizar_valor_filtro)
        )

        pendencias = base[status.isin({"pendente", "sem_historico"})] if filtrar_pendencias else base
        if limite is not None:
            pendencias = pendencias.head(limite)

        retorno: List[AttentionRecord] = []

        for _, linha in pendencias.iterrows():
            retorno.append(
                AttentionRecord(
                    ctrc=self._valor_linha(
                        linha,
                        [
                            "CTRC",
                            "NUMERO_CTRC",
                            "NUM_CTRC",
                        ],
                    ),
                    numero_nota=self._valor_linha(
                        linha,
                        [
                            "NRO_NOTA_FISCAL",
                            "NUMERO_NOTA_FISCAL",
                            "NUMERO_NOTA",
                            "NOTA_FISCAL",
                            "NF",
                        ],
                    ),
                    data_inclusao_ctrc=self._data_linha(
                        linha,
                        [
                            "EMISSAO_CTRC",
                            "DATA_EMISSAO_CTRC",
                            "DATA_INCLUSAO_CTRC",
                            "DATA_CTRC",
                        ],
                    ),
                    data_ocorrencia=(
                        self._data_linha(
                            linha,
                            [
                                "DATA_OCOR",
                                "DATA_OCORRENCIA",
                                "DIA_INCLUSAO_OCOR",
                                "DATA",
                            ],
                        )
                    ),
                    grupo_cliente=(
                        self._valor_logico_linha(
                            linha,
                            "grupo_cliente",
                        )
                    ),
                    cliente=(
                        self._valor_logico_linha(
                            linha,
                            "cliente",
                        )
                    ),
                    unidade=(
                        self._valor_logico_linha(
                            linha,
                            "unidade",
                        )
                    ),
                    tipo_operacao=(
                        self._valor_logico_linha(
                            linha,
                            "tipo_operacao",
                        )
                    ),
                    codigo_ocorrencia=(
                        self._valor_logico_linha(
                            linha,
                            "codigo_ocorrencia",
                        )
                    ),
                    descricao_ocorrencia=(
                        self._valor_linha(
                            linha,
                            [
                                "DESC_OCOR",
                                "DESCRICAO_OCORRENCIA",
                                "DESCRICAO_OCOR",
                            ],
                        )
                    ),
                    status_debito=(
                        self._valor_logico_linha(
                            linha,
                            "status_debito",
                        )
                    ),
                    regra_debito=(
                        self._valor_logico_linha(
                            linha,
                            "regra_debito",
                        )
                    ),
                    produto=(
                        self._valor_logico_linha(
                            linha,
                            "produto",
                        )
                    ),
                    valor_carga=(
                        self._numero_linha(
                            linha,
                            [
                                "VALOR_CARGA_CTE",
                                "VALOR_CARGA",
                                "VALOR_TOTAL_CARGA",
                            ],
                        )
                    ),
                    status_xml=self._valor_linha(
                        linha,
                        [
                            "STATUS_XML",
                            "XML_STATUS",
                        ],
                    ),
                    mensagem=self._valor_linha(
                        linha,
                        [
                            "MENSAGEM",
                            "MOTIVO",
                            "OBSERVACAO",
                        ],
                    ),
                )
            )

        return retorno

    # --------------------------------------------------
    # Helpers
    # --------------------------------------------------

    @staticmethod
    def _encontrar_coluna(
        df: pd.DataFrame,
        aliases: List[str],
    ) -> Optional[str]:
        for alias in aliases:
            if alias in df.columns:
                return alias

        return None

    @staticmethod
    def _serie_numerica(
        serie: pd.Series,
        *, preserve_missing: bool = False,
    ) -> pd.Series:
        if pd.api.types.is_numeric_dtype(
            serie
        ):
            parsed = pd.to_numeric(serie, errors="coerce")
            return parsed if preserve_missing else parsed.fillna(0.0)

        texto = (
            serie
            .fillna("")
            .astype(str)
            .str.strip()
            .str.replace(
                "R$",
                "",
                regex=False,
            )
            .str.replace(
                " ",
                "",
                regex=False,
            )
        )

        possui_virgula = texto.str.contains(
            ",",
            regex=False,
        )

        texto.loc[possui_virgula] = (
            texto.loc[possui_virgula]
            .str.replace(
                ".",
                "",
                regex=False,
            )
            .str.replace(
                ",",
                ".",
                regex=False,
            )
        )

        parsed = pd.to_numeric(
            texto,
            errors="coerce",
        )
        return parsed if preserve_missing else parsed.fillna(0.0)

    def _somar_coluna_numerica(
        self,
        df: pd.DataFrame,
        coluna: Optional[str],
    ) -> float:
        if coluna is None:
            return 0.0

        return float(
            self._serie_numerica(
                df[coluna]
            ).sum()
        )

    @staticmethod
    def _nunique(
        df: pd.DataFrame,
        coluna: Optional[str],
    ) -> int:
        if coluna is None:
            return 0

        valores = serie_texto(
            df,
            coluna,
        )

        valores = valores[
            valores.ne("")
            & valores.str.lower().ne("nan")
            & valores.str.lower().ne("none")
        ]

        return int(valores.nunique())

    @staticmethod
    def _contar_valores(
        df: pd.DataFrame,
        coluna: Optional[str],
    ) -> Dict[str, int]:
        if coluna is None:
            return {}

        serie = (
            serie_texto(
                df,
                coluna,
            )
            .map(normalizar_valor_filtro)
        )

        serie = serie[
            serie.ne("")
        ]

        return {
            str(chave): int(valor)
            for chave, valor in (
                serie.value_counts().items()
            )
        }

    @staticmethod
    def _buscar_contagem(
        contagens: Dict[str, int],
        *valores: str,
    ) -> int:
        chaves = {
            normalizar_valor_filtro(valor)
            for valor in valores
        }

        return sum(
            contagens.get(chave, 0)
            for chave in chaves
        )

    @staticmethod
    def _ranking_coluna(
        df: pd.DataFrame,
        coluna: Optional[str],
        categoria: str,
        limite: Optional[int],
    ) -> List[Dict[str, Any]]:
        if coluna is None:
            return []

        serie = serie_texto(
            df,
            coluna,
        )

        serie = serie[
            serie.ne("")
            & serie.str.lower().ne("nan")
            & serie.str.lower().ne("none")
        ]

        if serie.empty:
            return []

        contagem = (
            serie
            .value_counts()
            .rename_axis(categoria)
            .reset_index(
                name="quantidade"
            )
        )

        total = int(
            contagem[
                "quantidade"
            ].sum()
        )

        contagem["percentual"] = (
            contagem["quantidade"]
            / total
            * 100
            if total
            else 0
        )

        if limite is not None:
            contagem = contagem.head(
                limite
            )

        contagem["percentual"] = (
            contagem["percentual"]
            .round(2)
        )

        return dataframe_para_registros(
            contagem
        )

    @staticmethod
    def _acao_regra(
        regra: str,
    ) -> str:
        regra_normalizada = (
            str(regra)
            .strip()
            .upper()
        )

        mapa = {
            "CODIGO_CONFIRMADO": (
                "Manter a classificação como débito."
            ),
            "CODIGO_NAO_PARAMETRIZADO": (
                "Revisar o código de ocorrência e "
                "incluir na parametrização."
            ),
            "OCORRENCIA_DIVERGENTE": (
                "Validar o histórico e a ocorrência."
            ),
            "SEM_HISTORICO": (
                "Consultar o histórico no SSW."
            ),
        }

        return mapa.get(
            regra_normalizada,
            "Revisar o registro manualmente.",
        )

    @staticmethod
    def _valor_linha(
        linha: pd.Series,
        aliases: List[str],
    ) -> str:
        for alias in aliases:
            if alias not in linha.index:
                continue

            valor = linha.get(alias)

            if pd.isna(valor):
                continue

            texto = str(valor).strip()

            if texto:
                return texto

        return ""

    def _valor_logico_linha(
        self,
        linha: pd.Series,
        nome_logico: str,
    ) -> str:
        aliases = {
            "grupo_cliente": [
                "GRUPO_CLIENTE",
                "NOME_GRUPO_CLIENTE",
                "GRUPO_ECONOMICO",
            ],
            "cliente": [
                "NOME_PAGADOR",
                "CLIENTE",
                "NOME_CLIENTE",
                "PAGADOR",
            ],
            "unidade": [
                "UNID_OCOR",
                "UNIDADE_OCOR",
                "UNIDADE",
            ],
            "tipo_operacao": [
                "TIPO_OPERACAO",
                "AN_TIPO_OPERACAO",
                "TIPO_DE_OPERACAO",
                "OPERACAO",
            ],
            "codigo_ocorrencia": [
                "COD_OCOR",
                "CODIGO_OCORRENCIA",
            ],
            "status_debito": [
                "STATUS_VALIDACAO_DEBITO",
                "STATUS_DEBITO",
            ],
            "regra_debito": [
                "REGRA_VALIDACAO_DEBITO",
                "REGRA_DEBITO",
            ],
            "produto": [
                "DESCRICAO_PRODUTO_PREDOMINANTE",
                "PRODUTO_PREDOMINANTE",
                "PRODUTO",
            ],
        }

        return self._valor_linha(
            linha,
            aliases.get(
                nome_logico,
                [],
            ),
        )

    @staticmethod
    def _data_linha(
        linha: pd.Series,
        aliases: List[str],
    ):
        for alias in aliases:
            if alias not in linha.index:
                continue

            valor = pd.to_datetime(
                linha.get(alias),
                errors="coerce",
                dayfirst=True,
            )

            if pd.notna(valor):
                return valor.date()

        return None

    @staticmethod
    def _descricao_regra(
        regra: str,
    ) -> str:
        mapa = {
            "CODIGO_CONFIRMADO": (
                "Código classificado como débito"
            ),
            "CODIGO_NAO_PARAMETRIZADO": (
                "Código ainda não parametrizado"
            ),
            "OCORRENCIA_DIVERGENTE": (
                "Ocorrência divergente do histórico"
            ),
            "SEM_HISTORICO": (
                "Histórico não encontrado"
            ),
        }

        regra_normalizada = (
            str(regra)
            .strip()
            .upper()
        )

        return mapa.get(
            regra_normalizada,
            regra_normalizada
            .replace("_", " ")
            .title(),
        )

    def _numero_linha(
        self,
        linha: pd.Series,
        aliases: List[str],
    ) -> Optional[float]:
        for alias in aliases:
            if alias not in linha.index:
                continue
            raw = linha.get(alias)
            if raw is None or pd.isna(raw) or str(raw).strip() == "":
                return None

            serie = pd.Series(
                [linha.get(alias)]
            )

            valor = self._serie_numerica(
                serie
            ).iloc[0]

            return round(
                float(valor),
                2,
            )

        return None
