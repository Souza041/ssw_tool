import re
import xml.etree.ElementTree as ET

from requests import RequestException

from ssw.client import SSWClient
from ssw.settings import settings
from ssw.utils import dummy

from html import unescape
from urllib.parse import unquote

from datetime import datetime

import unicodedata


def normalizar_texto(texto: str) -> str:
    texto = str(texto).strip().upper()

    texto = unicodedata.normalize("NFKD", texto)
    texto = texto.encode("ASCII", "ignore").decode("ASCII")

    return texto

class CadastroClienteNaoEncontrado(ValueError):
    pass


def normalizar_documento(documento: str) -> str:
    documento = str(documento or "").strip()

    if not documento:
        return ""

    documento = re.sub(r"[.\-/\s]", "", documento)

    if not re.fullmatch(r"(?:[0-9]{11}|[0-9]{14})", documento):
        raise ValueError(
            "DOCUMENTO CLIENTE inválido. "
            "Informe um CPF ou CNPJ completo."
        )

    return documento


def _localidade_cadastro(cadastro: dict) -> tuple[str, str, bool]:
    cidade = " ".join(normalizar_texto(cadastro.get("cidade") or "").split())
    uf = normalizar_texto(cadastro.get("uf") or "")
    localidade = " ".join(normalizar_texto(cadastro.get("cidade_uf") or "").split())
    match = re.fullmatch(r"(.+?)\s*[/\-]\s*([A-Z]{2})", localidade)
    if match:
        cidade_composta, uf_composta = match.groups()
        conflito = bool(
            (cidade and cidade != cidade_composta) or (uf and uf != uf_composta)
        )
        return cidade or cidade_composta, uf or uf_composta, conflito
    return cidade, uf, False


def _exibir_localidade(cidade: str, uf: str) -> str:
    def seguro(valor: str) -> str:
        digitos = re.sub(r"\D", "", valor)
        return "inválido" if len(digitos) >= 11 else (" ".join(valor.split())[:80] or "ausente")

    return f"{seguro(cidade)}/{seguro(uf)}"


class OP001Coleta:
    def __init__(self, client: SSWClient) -> None:
        self.client = client

    def open(self, unidade: str | None = None) -> None:
        unidade = unidade or settings.unidade

        self.client.post(
            "/bin/menu01",
            {
                "act": "TRO",
                "f2": unidade,
                "f3": "001",
                "dummy": dummy(),
            },
        )

        self.client.post(
            "/bin/ssw0017",
            {
                "sequencia": "1",
                "dummy": dummy(),
            },
        )

    def _gerar_solicitante(self, identificador: str) -> str:
        identificador = re.sub(r"\D", "", str(identificador))
        return f"AUT{identificador}"[:20]

    def consultar_remetente(self, cnpj: str) -> dict:
        response = self.client.get(
            "/bin/ssw0017",
            params={
                "ajax": "S",
                "emit": cnpj,
                "dummy": dummy(),
            },
        )

        root = ET.fromstring(response.text)

        def get(tag: str) -> str:
            el = root.find(tag)
            return el.text.strip() if el is not None and el.text else ""

        return {
            "nome_curva": get("nome_curva"),
            "nome": get("nome"),
            "endereco": get("ende"),
            "numero": get("num"),
            "bairro": get("bair"),
            "cep": get("cep"),
            "setor": get("set"),
            "pagador": get("pag"),
            "latitude": get("lat"),
            "longitude": get("lng"),
            "complemento": get("comple"),
            "cidade": get("cid"),
            "uf": get("uf"),
            "cidade_uf": f"{get('cid')} / {get('uf')}" if get("cid") and get("uf") else "",
            "filial": get("fil"),
        }

    def salvar_coleta_reversa(
        self,
        solicitante: str,
        tipo_frete: str,
        cnpj_remetente: str,
        nota_fiscal: str,
        cnpj_destinatario: str,
        data_programada: str,
        hora_limite: str,
        especie: str = "001",
        especie_descricao: str = " DIVERSOS",
        volumes: str = "1",
        peso: str = "1,000",
        m3: str = "1,0000",
        peso_calculo: str = "250,000",
        valor_mercadoria: str = "1,00",
    ) -> dict:
        remetente = self.consultar_remetente(cnpj_remetente)

        payload = {
            "act": "SAVECOL",
            "f5": data_programada,
            "f24": "N",
            "cod_fil": "#cod_fil#",
            "devolucao": "REVERSA",

            "f30": solicitante,
            "f31": tipo_frete,

            "f33": remetente["nome"],
            "f35": cnpj_remetente,
            "_nome_emit": remetente["nome_curva"],

            "f37": nota_fiscal,
            "f39": remetente["endereco"],
            "f40": remetente["numero"],
            "comple_local_coleta": remetente["complemento"],
            "f41": remetente["bairro"],
            "f44": remetente["cep"],

            # Estes vieram do HAR. Depois podemos buscar dinamicamente se necessário.
            "cid_col": remetente.get("cidade_uf") or remetente.get("cidade") or "",
            "fil_col": remetente.get("filial") or "",

            "f48": cnpj_destinatario,
            "_nome_dest": "ELECTROLUX DO BRASI A2",
            "ed": "(ED)",

            "f51": cnpj_destinatario,
            "_nome_pag": "ELECTROLUX DO BRASI A2",
            "credito": "Banco",
            "ent": " ",

            "cad_cli_cnpj": "#cad_cli_cnpj#",
            "cad_cli_cfop_descr": "#cad_cli_cfop_descr#",
            "cad_cli_cidade_uf": "#cad_cli_cidade_uf#",

            "id_local_entrega": "JOAO LUNARDELLI,2205",
            "vlr_loc": "0,00",
            "setor": remetente.get("setor", ""),
            "id_cidade_entrega": "CURITIBA/PR",
            "fil_ent": "CWB",

            "id_data_prog": data_programada,
            "id_hora_limite": hora_limite,
            "id_especie": especie,
            "especie_descricao": especie_descricao,
            "id_qtde_vol": volumes,
            "id_peso": peso,
            "id_m3": m3,
            "id_peso_calculo": peso_calculo,

            "cubatot": "0,0000",
            "id_merc_vlr": valor_mercadoria,

            "verReload": "N",
            "latitude": remetente["latitude"],
            "longitude": remetente["longitude"],
            "customPedido": "",
            "dummy": dummy(),
        }

        for i in range(1, 21):
            payload[f"cuba{i}"] = "0,0000"

        response = self.client.post("/bin/ssw0017", payload)

        html_final = response.text

        if self.eh_popup_unidade_nao_atendida(html_final):
            html_final = self.confirmar_unidade_remetente(html_final)

        return self.extrair_resultado(html_final)

    def extrair_hidden_inputs(self, html: str) -> dict:
        decoded = unquote(unescape(html or ""))

        inputs = re.findall(
            r'<input[^>]+type=hidden[^>]+>',
            decoded,
            flags=re.I,
        )

        data = {}

        for input_html in inputs:
            name_match = re.search(r'name=["\']?([^"\'>\s]+)', input_html, flags=re.I)
            value_match = re.search(r'value=["\']([^"\']*)', input_html, flags=re.I)

            if name_match:
                name = name_match.group(1)
                value = value_match.group(1) if value_match else ""
                data[name] = value

        return data


    def eh_popup_unidade_nao_atendida(self, html: str) -> bool:
        decoded = unquote(unescape(html or "")).lower()

        return (
            "cadastrar na minha unidade" in decoded
            and "continuar e cadastrar na unidade do remetente" in decoded
            and "btn_99999" in decoded
        )


    def confirmar_unidade_remetente(self, html: str) -> str:
        payload = self.extrair_hidden_inputs(html)

        payload["act"] = "SAVECOL"
        payload["btn_99999"] = "2"
        payload["dummy"] = dummy()

        response = self.client.post("/bin/ssw0017", payload)

        return response.text

    def extrair_resultado(self, html: str) -> dict:
        decoded = unquote(unescape(html or ""))

        texto_limpo = re.sub(r"<br\s*/?>", " ", decoded, flags=re.I)
        texto_limpo = re.sub(r"<.*?>", " ", texto_limpo)
        texto_limpo = re.sub(r"\s+", " ", texto_limpo).strip()

        match = re.search(
            r"Coleta\s+([A-Z][A-Z0-9]{2})\s+(\d+).*?INCLU[IÍ]DA\s+com\s+sucesso",
            texto_limpo,
            flags=re.I,
        )

        match_seq = re.search(r"seq_coleta=(\d+)", decoded)

        if match:
            filial = match.group(1).upper()
            numero = match.group(2)

            return {
                "sucesso": True,
                "filial": filial,
                "numero_coleta": numero,
                "coleta": f"{filial}{numero}",
                "seq_coleta": match_seq.group(1) if match_seq else "",
                "mensagem": f"Coleta {filial} {numero} incluída com sucesso.",
                "raw": decoded[:1000],
            }

        return {
            "sucesso": False,
            "filial": "",
            "numero_coleta": "",
            "coleta": "",
            "seq_coleta": match_seq.group(1) if match_seq else "",
            "mensagem": texto_limpo[:500],
            "raw": decoded[:3000],
        }

    def salvar_coleta_nfd(
        self,
        nfd: str,
        cnpj: str,
        solicitante: str = "AutomacaoColeta",
        tipo_frete: str = "F",
        cnpj_destinatario: str = "76487032004031",
        hora_limite: str = "1800",
    ) -> dict:
        hoje = datetime.now().strftime("%d%m%y")

        # Gera um solicitante único para evitar bloqueio de duplicidade do SSW
        nfd_limpa = re.sub(r"\D", "", str(nfd))
        solicitante = self._gerar_solicitante(nfd)

        return self.salvar_coleta_reversa(
            solicitante=solicitante,
            tipo_frete=tipo_frete,
            cnpj_remetente=str(cnpj).strip(),
            nota_fiscal=str(nfd).strip(),
            cnpj_destinatario=cnpj_destinatario,
            data_programada=hoje,
            hora_limite=hora_limite,
            especie="001",
            especie_descricao=" DIVERSOS",
            volumes="1",
            peso="1,000",
            m3="1,0000",
            peso_calculo="250,000",
            valor_mercadoria="1,00",
        )

    def consultar_lista_clientes(self, nome_cliente: str) -> list[dict]:
        response = self.client.get(
            "/bin/ssw0017",
            params={
                "ajax": "S",
                "lista": nome_cliente,
                "tipo": "N",
                "dummy": dummy(),
            },
        )

        decoded = unquote(unescape(response.text or ""))

        cnpjs = re.findall(r"<cgc>(.*?)</cgc>", decoded, flags=re.I | re.S)
        nomes = re.findall(r"<nome>(.*?)</nome>", decoded, flags=re.I | re.S)
        cidades = re.findall(r"<cidade>(.*?)</cidade>", decoded, flags=re.I | re.S)
        if not len(cnpjs) == len(nomes) == len(cidades):
            raise ValueError("A busca por nome retornou uma lista de cadastros incompleta.")

        clientes = []

        for cnpj, nome, cidade in zip(cnpjs, nomes, cidades):
            clientes.append({
                "cnpj": re.sub(r"\D", "", cnpj),
                "nome": re.sub(r"\s+", " ", nome).strip(),
                "cidade": re.sub(r"\s+", " ", cidade).strip().upper(),
            })

        return clientes

    def selecionar_cliente_por_destino(
        self,
        nome_cliente: str,
        municipio_destino: str,
        uf_destino: str,
    ) -> dict:
        clientes = self.consultar_lista_clientes(nome_cliente)

        alvo = normalizar_texto(
            f"{municipio_destino} / {uf_destino}"
        )

        correspondencias = [
            cliente for cliente in clientes
            if normalizar_texto(cliente["cidade"]) == alvo
        ]
        if len(correspondencias) == 1:
            return correspondencias[0]
        if correspondencias:
            raise CadastroClienteNaoEncontrado(
                "Mais de um cadastro encontrado pelo nome no município e UF. "
                "Informe o CPF ou CNPJ completo do cliente."
            )

        raise CadastroClienteNaoEncontrado(
            f"Nenhum cadastro encontrado para {nome_cliente} em {alvo}. "
            f"Opções encontradas: {[c['cidade'] for c in clientes]}"
        )


    def consultar_previsao_entrega(
        self,
        cidade: str,
        uf: str,
        cnpj_emitente: str,
        cnpj_destinatario: str,
        cnpj_pagador: str,
        data_programada: str,
    ) -> str:
        response = self.client.get(
            "/bin/ssw0017",
            params={
                "ajax": "S",
                "prev": "S",
                "nome": cidade,
                "uf": uf,
                "cgc_emit": cnpj_emitente,
                "cgc_dest": cnpj_destinatario,
                "cgc_pag": cnpj_pagador,
                "data_prog": data_programada,
                "dummy": dummy(),
            },
        )

        return response.text

    def consultar_cliente(self, cnpj: str) -> dict:
        response = self.client.get(
            "/bin/ssw0017",
            params={
                "ajax": "S",
                "emit": str(cnpj).strip(),
                "dummy": dummy(),
            },
        )

        root = ET.fromstring(response.text)
        if any(len(list(root.iter(tag))) > 1 for tag in ("nome", "cid", "uf", "cidade_uf", "cgc")):
            raise ValueError("A consulta por documento retornou um cadastro ambíguo.")

        def get(tag: str) -> str:
            el = root.find(tag)
            return el.text.strip() if el is not None and el.text else ""

        return {
            "nome_curva": get("nome_curva"),
            "nome": get("nome"),
            "endereco": get("ende"),
            "numero": get("num"),
            "bairro": get("bair"),
            "cep": get("cep"),
            "setor": get("set"),
            "pagador": get("pag"),
            "latitude": get("lat"),
            "longitude": get("lng"),
            "complemento": get("comple"),
            "cidade": get("cid"),
            "uf": get("uf"),
            "cidade_uf": get("cidade_uf"),
            "documento": get("cgc"),
            "filial": get("fil"),
            "credito": get("credito"),
        }

    def consultar_destinatario(self, cnpj: str) -> dict:
        response = self.client.get(
            "/bin/ssw0017",
            params={
                "ajax": "S",
                "dest": str(cnpj).strip(),
                "dummy": dummy(),
            },
        )

        root = ET.fromstring(response.text)

        def get(tag):
            el = root.find(tag)
            return el.text.strip() if el is not None and el.text else ""

        return {
            "nome": get("nome"),
            "cidade": get("cid"),
            "uf": get("uf"),
            "pagador": get("pag"),
            "local_entrega": get("ent"),
        }

    def _consultar_localidade_coleta(self, documento: str, cep: str, numero: str) -> str:
        response = self.client.get("/bin/ssw0017", params={
            "ajax": "S", "cep": cep, "id": "44",  # CEP de coleta no formulário OP001.
            "emit_cgc": documento, "num": numero, "dummy": dummy(),
        })
        root = ET.fromstring(response.text)
        if (root.tag != "cep" or len(root.findall("_3")) != 1 or len(root.findall("_4")) != 1
                or root.findtext("_0", "").strip() == "MENSAGEM" or root.findtext("_4", "").strip() != "COL"):
            raise ValueError("O SSW não confirmou a localidade pelo CEP de coleta.")
        return root.findtext("_3", "").strip()

    def _consultar_filial_coleta(self, documento: str, cep: str, peso: str, mercadoria: str) -> str:
        response = self.client.get("/bin/ssw0017", params={
            "ajax": "S", "fil_lemb": "", "cgc_lemb": documento, "cep_lemb": cep,
            "peso_lemb": peso, "merc_lemb": mercadoria, "dummy": dummy(),
        })
        root = ET.fromstring(response.text)
        filial = root.findtext("_1", "").strip()
        if (root.tag != "fil_lemb" or not len(root) or root[0].tag != "_1"
                or len(root.findall("_1")) != 1 or not re.fullmatch(r"[A-Z0-9]{3}", filial)):
            raise ValueError("O SSW não confirmou a filial de coleta.")
        return filial


    def definir_mercadoria_cliente(self, cnpj_destinatario: str) -> dict:
        cnpj = re.sub(r"\D", "", str(cnpj_destinatario))

        if cnpj == "62058318000695":
            return {
                "id_cod_merc": "9",
                "aux_mercadoria": "L.BRANCA",
            }

        return {
            "id_cod_merc": "127",
            "aux_mercadoria": "WHP PECAS M3 ATE 0,333",
        }


    def continuar_fluxo_coleta(self, html: str) -> str:
        html_atual = html

        for _ in range(8):
            decoded = unquote(unescape(html_atual or ""))

            if "Coleta" in decoded and "INCLU" in decoded.upper():
                return html_atual

            payload = self.extrair_hidden_inputs(decoded)

            if not payload:
                return html_atual

            if "btn_99999" in payload:
                payload["btn_99999"] = "2"

            if "btn_156" in payload:
                payload["btn_156"] = "S"

            if "id_merc_vlr" in payload and not payload.get("id_merc_vlr"):
                payload["id_merc_vlr"] = "1,00"

            payload["dummy"] = dummy()

            response = self.client.post("/bin/ssw0017", payload, retries=1)
            html_atual = response.text

            if not payload:
                print("[OP001] Sem payload para continuar. Retorno:")
                print(decoded[:1500])
                return html_atual

        return html_atual

    def salvar_coleta_transporte(
        self,
        nome_cliente: str,
        municipio_destino: str,
        uf_destino: str,
        transporte: str,
        ordem_inversa: str,
        cnpj_destinatario: str,
        data_programada: str | None = None,
        hora_limite: str = "1800",
        solicitante: str = "AutomacaoColeta",
        tipo_frete: str = "F",
        documento_cliente: str = "",
        progress=None
    ) -> dict:
        if data_programada is None:
            data_programada = datetime.now().strftime("%d%m%y")

        documento = normalizar_documento(documento_cliente)

        log = progress if progress is not None else print
        peso_calculo = "250,000"
        mercadoria = self.definir_mercadoria_cliente(cnpj_destinatario)

        try:
            cliente = self.selecionar_cliente_por_destino(
                nome_cliente=nome_cliente,
                municipio_destino=municipio_destino,
                uf_destino=uf_destino,
            )

        except CadastroClienteNaoEncontrado:
            if not documento:
                raise

            cliente = None

        if cliente is not None and documento:
            try:
                documento_encontrado = normalizar_documento(cliente["cnpj"])
            except ValueError:
                documento_encontrado = ""

            if documento_encontrado != documento:
                log(
                    "[OP001] Documento divergente na busca "
                    "por nome. Iniciando fallback."
                )
                cliente = None

        if cliente is None:
            tipo_documento = (
                "CPF" if len(documento) == 11 else "CNPJ"
            )

            log(
                f"[OP001] Consultando cadastro pelo {tipo_documento}."
            )

            try:
                remetente = self.consultar_cliente(documento)
            except RequestException:
                raise ValueError("Falha HTTP na consulta do cadastro pelo documento.") from None

            if not remetente.get("nome"):
                raise CadastroClienteNaoEncontrado(
                    "Cadastro não localizado pelo documento."
                )

            cidade_esperada = " ".join(normalizar_texto(municipio_destino or "").split())
            uf_esperada = normalizar_texto(uf_destino)
            cidade_encontrada, uf_encontrada, conflito = _localidade_cadastro(remetente)

            def localidade():
                return (
                    f"Planilha: {_exibir_localidade(cidade_esperada, uf_esperada)}. "
                    f"Cadastro do remetente: {_exibir_localidade(cidade_encontrada, uf_encontrada)}."
                )

            documento_retornado = remetente.get("documento")
            if documento_retornado:
                try:
                    documento_confirmado = normalizar_documento(documento_retornado) == documento
                except ValueError:
                    documento_confirmado = False
                if not documento_confirmado:
                    raise ValueError(f"O documento retornado pelo cadastro diverge da planilha. {localidade()}")

            if conflito:
                raise ValueError(f"Município ou UF conflitante na resposta do cadastro. {localidade()}")
            cep = remetente.get("cep") or ""
            cep_valido = re.fullmatch(r"[0-9]{5}-?[0-9]{3}", cep)
            if ((not cidade_encontrada or not uf_encontrada) and cep_valido
                    and remetente.get("endereco") and cidade_esperada and uf_esperada):
                try:
                    cidade_uf = self._consultar_localidade_coleta(documento, cep, remetente.get("numero") or "")
                except RequestException:
                    raise ValueError(f"Falha HTTP na consulta do CEP de coleta. {localidade()}") from None
                except ValueError as exc:
                    raise ValueError(f"{exc} {localidade()}") from None
                cidade_cep, uf_cep, _ = _localidade_cadastro({"cidade_uf": cidade_uf})
                if (cidade_encontrada and cidade_encontrada != cidade_cep) or (uf_encontrada and uf_encontrada != uf_cep):
                    raise ValueError(f"Município ou UF do CEP conflitante com o cadastro. {localidade()}")
                remetente["cidade_uf"] = cidade_uf
                cidade_encontrada, uf_encontrada = cidade_cep, uf_cep

            if not all((cidade_esperada, cidade_encontrada)) or not all(
                re.fullmatch(r"[A-Z]{2}", uf) for uf in (uf_esperada, uf_encontrada)
            ):
                raise ValueError(f"Município ou UF ausente ou inválido. {localidade()}")
            if (cidade_encontrada, uf_encontrada) != (cidade_esperada, uf_esperada) and not documento_retornado:
                raise ValueError(
                    "Município ou UF divergente e a resposta não confirmou o documento. "
                    f"{localidade()}"
                )

            if not all(
                remetente.get(campo)
                for campo in ("endereco", "cep")
            ):
                raise ValueError(
                    "Cadastro localizado pelo documento, "
                    f"mas possui dados insuficientes para coleta. {localidade()}"
                )

            if not remetente.get("filial"):
                if not cep_valido:
                    raise ValueError(f"CEP inválido para consultar a filial de coleta. {localidade()}")
                try:
                    remetente["filial"] = self._consultar_filial_coleta(
                        documento, cep, peso_calculo, mercadoria["id_cod_merc"],
                    )
                except RequestException:
                    raise ValueError(f"Falha HTTP na consulta da filial de coleta. {localidade()}") from None
                except ValueError as exc:
                    raise ValueError(f"{exc} {localidade()}") from None

            cnpj_remetente = documento

            if (cidade_encontrada, uf_encontrada) == (cidade_esperada, uf_esperada):
                log("[OP001] Cadastro localizado pelo documento. Município e UF confirmados.")
            else:
                log(f"[OP001] Documento confirmado pelo cadastro do remetente. {localidade()}")

        else:
            cnpj_remetente = cliente["cnpj"]
            remetente = self.consultar_cliente(cnpj_remetente)
        destinatario = self.consultar_destinatario(cnpj_destinatario)

        print("[DESTINATARIO]", destinatario)

        id_cidade_entrega = ""

        if destinatario.get("cidade") and destinatario.get("uf"):
            id_cidade_entrega = (
                f"{destinatario['cidade']}/{destinatario['uf']}"
            )

        fil_ent = destinatario.get("filial") or ""
        setor = destinatario.get("setor") or ""

        if id_cidade_entrega and "/" in id_cidade_entrega:
            cidade_prev, uf_prev = [parte.strip() for parte in id_cidade_entrega.split("/", 1)]

            self.consultar_previsao_entrega(
                cidade=cidade_prev,
                uf=uf_prev,
                cnpj_emitente=cnpj_remetente,
                cnpj_destinatario=cnpj_destinatario,
                cnpj_pagador=cnpj_destinatario,
                data_programada=data_programada,
            )

        cnpj_dest_limpo = re.sub(r"\D", "", str(cnpj_destinatario))

        if cnpj_dest_limpo == "59105999006974":
            self.consultar_previsao_entrega(
                cidade="SAO PAULO",
                uf="SP",
                cnpj_emitente=cnpj_remetente,
                cnpj_destinatario=cnpj_destinatario,
                cnpj_pagador=cnpj_destinatario,
                data_programada=data_programada,
            )

            id_cidade_entrega = "SAO PAULO/SP"
            fil_ent = "GRU"
            setor = "858"

        observacao = f"{transporte} {ordem_inversa}".strip()

        print("[DEBUG OP001]")
        print("cnpj_destinatario:", cnpj_destinatario)
        print("destinatario:", destinatario)
        print("id_cidade_entrega:", id_cidade_entrega)
        print("fil_ent:", fil_ent)
        print("setor:", setor)

        transporte_limpo = re.sub(r"\D", "", str(transporte))
        ordem_limpa = re.sub(r"\D", "", str(ordem_inversa))

        identificador = transporte_limpo or ordem_limpa

        solicitante_unico = self._gerar_solicitante(transporte)

        observacao = (
            f"TRANSPORTE: {transporte} | "
            f"ORDEM: {ordem_inversa}"
        ).strip()

        payload = {
            "act": "SAVECOL",
            "f5": data_programada,
            "f24": "N",
            "cod_fil": "#cod_fil#",
            "devolucao": "REVERSA",

            "f30": solicitante_unico,
            "f31": tipo_frete,

            "f33": remetente.get("nome"),
            "f35": cnpj_remetente,
            "_nome_emit": remetente.get("nome_curva") or remetente.get("nome"),

            "f37": "",
            "f39": remetente.get("endereco"),
            "f40": remetente.get("numero"),
            "comple_local_coleta": remetente.get("complemento"),
            "f41": remetente.get("bairro"),
            "f44": remetente.get("cep"),

            "cid_col": remetente.get("cidade_uf") or remetente.get("cidade"),
            "fil_col": remetente.get("filial"),

            "f48": cnpj_destinatario,
            "_nome_dest": destinatario.get("nome_curva") or destinatario.get("nome"),
            "ed": "(ED)",

            "f51": cnpj_destinatario,
            "_nome_pag": destinatario.get("nome_curva") or destinatario.get("nome"),
            "credito": destinatario.get("credito") or "Banco",
            "ent": " ",

            "cad_cli_cnpj": "#cad_cli_cnpj#",
            "cad_cli_cfop_descr": "#cad_cli_cfop_descr#",
            "cad_cli_cidade_uf": "#cad_cli_cidade_uf#",

            "id_local_entrega": destinatario.get("local_entrega", ""),
            "vlr_loc": "0,00",
            "setor": setor,
            "id_cidade_entrega": id_cidade_entrega,
            "fil_ent": fil_ent,

            "id_data_prog": data_programada,
            "id_hora_limite": hora_limite,

            "id_especie": "001",
            "especie_descricao": " DIVERSOS",
            "id_qtde_vol": "1",
            "id_peso": "1,000",
            "id_m3": "1,0000",
            "id_peso_calculo": peso_calculo,

            "id_cod_merc": mercadoria["id_cod_merc"],
            "aux_mercadoria": mercadoria["aux_mercadoria"],
            "cubatot": "0,0000",
            "id_merc_vlr": "1,00",

            "id_obs1": observacao,
            "customPedido": f"|{transporte}|{ordem_inversa}",
            "-2": transporte,
            "-1": ordem_inversa,

            "verReload": "N",
            "latitude": remetente.get("latitude"),
            "longitude": remetente.get("longitude"),

            "dummy": dummy(),
        }

        for i in range(1, 21):
            payload[f"cuba{i}"] = "0,0000"

        print("[DEBUG PAYLOAD CIDADE]")
        print("f48:", payload.get("f48"))
        print("f51:", payload.get("f51"))
        print("id_cidade_entrega:", payload.get("id_cidade_entrega"))
        print("fil_ent:", payload.get("fil_ent"))
        print("setor:", payload.get("setor"))

        try:
            response = self.client.post("/bin/ssw0017", payload, retries=1)
            html_final = self.continuar_fluxo_coleta(response.text)
        except RequestException:
            from ssw.browser_transport import SSWUncertainResultError

            raise SSWUncertainResultError(
                "Resultado da coleta incerto. Confira o SSW antes de repetir."
            ) from None

        return self.extrair_resultado(html_final)
