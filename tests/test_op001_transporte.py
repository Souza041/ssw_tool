import base64
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openpyxl import Workbook, load_workbook
from requests import HTTPError, Timeout

from modules.local_agent import ssw_tasks
from modules.local_agent.executor import ExecutionContext
from operations.op001.batch_transporte import processar_planilha_transporte
from operations.op001.coleta import CadastroClienteNaoEncontrado, OP001Coleta
from ssw.browser_transport import SSWUncertainResultError
from ssw.client import SSWClient


@pytest.fixture
def transporte():
    client = Mock()
    client.post.return_value.text = "Coleta CWB 456 INCLUÍDA com sucesso"
    client.get.return_value.text = (
        "<cadastro><nome>Cliente</nome><cid>São José</cid><uf>sc</uf>"
        "<ende>Rua Teste</ende><cep>00000000</cep><fil>FLN</fil></cadastro>"
    )
    operation = OP001Coleta(client)
    operation.consultar_lista_clientes = Mock()
    operation.consultar_destinatario = Mock(return_value={"nome": "Destinatário"})
    operation.definir_mercadoria_cliente = Mock(return_value={"id_cod_merc": "1", "aux_mercadoria": ""})
    return operation


def executar_transporte(operation, documento=""):
    return operation.salvar_coleta_transporte(
        nome_cliente="Cliente", municipio_destino="SAO JOSE", uf_destino="SC",
        transporte="123", ordem_inversa="456", cnpj_destinatario="00000000000000",
        documento_cliente=documento, progress=Mock(),
    )


@pytest.mark.parametrize("documento", ["", "   ", "01.234.567/0001-89"])
def test_transporte_prioriza_cadastro_unico_por_nome(transporte, documento):
    transporte.consultar_lista_clientes.return_value = [{"cnpj": "01234567000189", "cidade": "São José / SC"}]
    assert executar_transporte(transporte, documento)["sucesso"]
    transporte.consultar_lista_clientes.assert_called_once_with("Cliente")
    assert transporte.client.get.call_args.kwargs["params"]["emit"] == "01234567000189"
    transporte.client.get.assert_called_once()
    transporte.client.post.assert_called_once()


@pytest.mark.parametrize(("documento", "normalizado"), [
    ("012.345.678-90", "01234567890"), ("01.234.567/0001-89", "01234567000189"),
])
@pytest.mark.parametrize("busca", ["vazia", "divergente", "ambigua", "documento_incompleto"])
def test_transporte_fallback_consulta_documento_exato_e_envia_uma_vez(transporte, documento, normalizado, busca):
    candidatos = [{"cnpj": "00000000000000", "cidade": "São José / SC"}]
    if busca == "ambigua":
        candidatos.append({"cnpj": "11111111111111", "cidade": "São José / SC"})
    if busca == "documento_incompleto":
        candidatos[0]["cnpj"] = "123"
    transporte.consultar_lista_clientes.return_value = [] if busca == "vazia" else candidatos
    parent = Mock()
    parent.attach_mock(transporte.consultar_lista_clientes, "nome")
    parent.attach_mock(transporte.client.get, "documento")
    parent.attach_mock(transporte.client.post, "envio")
    assert executar_transporte(transporte, documento)["sucesso"]
    assert [call[0] for call in parent.mock_calls] == ["nome", "documento", "envio"]
    assert transporte.client.get.call_args.kwargs["params"]["emit"] == normalizado
    assert transporte.client.post.call_args.args[1]["f35"] == normalizado
    assert transporte.client.post.call_args.args[1]["act"] == "SAVECOL"
    assert transporte.client.post.call_args.kwargs["retries"] == 1


def test_transporte_nao_escolhe_primeiro_resultado_ambiguo_sem_documento(transporte):
    transporte.consultar_lista_clientes.return_value = [
        {"cnpj": "00000000000000", "cidade": "São José / SC"},
        {"cnpj": "11111111111111", "cidade": "São José / SC"},
    ]
    with pytest.raises(CadastroClienteNaoEncontrado, match="Mais de um cadastro"):
        executar_transporte(transporte)
    transporte.client.get.assert_not_called()
    transporte.client.post.assert_not_called()


@pytest.mark.parametrize(("xml", "message"), [
    ("<cadastro/>", "não localizado"),
    ("<cadastro><nome>Cliente</nome><cid>Curitiba</cid><uf>SC</uf></cadastro>", "divergente"),
    ("<cadastro><nome>Cliente</nome><cid>São José</cid><uf>PR</uf></cadastro>", "divergente"),
    ("<cadastro><nome>A</nome><nome>B</nome></cadastro>", "ambíguo"),
    ("<cadastro><nome>A</nome><cid>São José</cid><uf>SC</uf></cadastro>", "insuficientes"),
])
def test_transporte_fallback_recusa_cadastro_invalido_sem_envio(transporte, xml, message):
    transporte.consultar_lista_clientes.return_value = []
    transporte.client.get.return_value.text = xml
    with pytest.raises(ValueError, match=message):
        executar_transporte(transporte, "012.345.678-90")
    transporte.client.post.assert_not_called()


def _fixture_cadastro(nome):
    return (Path(__file__).parent / "fixtures/op001" / nome).read_text(encoding="utf-8")


@pytest.mark.parametrize(("documento", "normalizado"), [
    ("01.234.567/0001-89", "01234567000189"),
    ("012.345.678-90", "01234567890"),
])
def test_fallback_reproduz_consultas_de_cep_e_filial_do_har(transporte, documento, normalizado):
    transporte.consultar_lista_clientes.return_value = []
    transporte.client.get.side_effect = [
        SimpleNamespace(text=_fixture_cadastro(name))
        for name in ("emit_sem_elementos_localidade.xml", "cep_coleta.xml", "filial_coleta.xml")
    ]
    assert executar_transporte(transporte, documento)["sucesso"]
    paths = [call.args[0] for call in transporte.client.get.call_args_list]
    assert paths == ["/bin/ssw0017"] * 3
    params = [call.kwargs["params"] for call in transporte.client.get.call_args_list]
    for item in params:
        assert item.pop("dummy")
    assert params == [
        {"ajax": "S", "emit": normalizado},
        {"ajax": "S", "cep": "00000000", "id": "44", "num": "1", "emit_cgc": normalizado},
        {"ajax": "S", "fil_lemb": "", "cgc_lemb": normalizado, "cep_lemb": "00000000",
         "peso_lemb": "250,000", "merc_lemb": "1"},
    ]
    transporte.client.post.assert_called_once()
    payload = transporte.client.post.call_args.args[1]
    assert (payload["f35"], payload["cid_col"], payload["fil_col"]) == (normalizado, "São José / SC", "ABC")
    assert transporte.client.post.call_args.kwargs["retries"] == 1


@pytest.mark.parametrize(("cep_xml", "filial_xml", "message", "requests_count"), [
    ("<cep/>", None, "Cadastro do remetente: ausente/ausente", 2),
    ("<cep><_3>Curitiba / PR</_3><_4>COL</_4></cep>", None, "CURITIBA/PR", 2),
    ("<cep><_3>São José / SC</_3><_4>COL</_4></cep>", "<fil_lemb><_1>ERRO</_1></fil_lemb>", "filial de coleta", 3),
    ("<cep><_3>São José / SC</_3><_4>COL</_4></cep>", "<fil_lemb><_1>ABC</_1><_1>DEF</_1></fil_lemb>", "filial de coleta", 3),
])
def test_emit_incompleto_sem_confirmacao_complementar_nao_autoriza_envio(
    transporte, cep_xml, filial_xml, message, requests_count,
):
    responses = [_fixture_cadastro("emit_sem_elementos_localidade.xml"), cep_xml]
    if filial_xml:
        responses.append(filial_xml)
    transporte.client.get.side_effect = [SimpleNamespace(text=xml) for xml in responses]
    transporte.consultar_lista_clientes.return_value = []
    with pytest.raises(ValueError, match=message):
        executar_transporte(transporte, "01.234.567/0001-89")
    assert transporte.client.get.call_count == requests_count
    transporte.client.post.assert_not_called()


@pytest.mark.parametrize("etapa", ["cadastro", "CEP", "filial"])
def test_transporte_oculta_documento_na_falha_http_das_consultas(transporte, etapa):
    transporte.consultar_lista_clientes.return_value = []
    respostas = {
        "cadastro": [],
        "CEP": ["emit_sem_elementos_localidade.xml"],
        "filial": ["emit_sem_elementos_localidade.xml", "cep_coleta.xml"],
    }
    transporte.client.get.side_effect = [
        SimpleNamespace(text=_fixture_cadastro(nome)) for nome in respostas[etapa]
    ] + [HTTPError("HTTP 503 em /bin/ssw0017?emit_cgc=01234567000189")]
    with pytest.raises(ValueError, match=f"Falha HTTP na consulta .*{etapa}") as error:
        executar_transporte(transporte, "01.234.567/0001-89")
    assert "01234567000189" not in str(error.value)
    transporte.client.post.assert_not_called()


@pytest.mark.parametrize(("documento", "normalizado"), [
    ("012.345.678-90", "01234567890"), ("01234567890", "01234567890"),
    ("01.234.567/0001-89", "01234567000189"), ("01234567000189", "01234567000189"),
])
def test_transporte_le_documento_da_coluna_g_e_localidade_composta(tmp_path, transporte, documento, normalizado):
    transporte.consultar_lista_clientes.return_value = []
    transporte.client.get.return_value.text = (
        "<cadastro><nome>Cliente</nome><cidade_uf>São  José/SC</cidade_uf>"
        "<ende>Rua Teste</ende><cep>00000000</cep><fil>FLN</fil></cadastro>"
    )
    source, target = tmp_path / "entrada.xlsx", tmp_path / "saida.xlsx"
    workbook = Workbook()
    workbook.active.append([
        "CNPJ_DESTINATARIO", "NUMERO DO TRANSPORTE", "ORDEM DE VENDA / ORDEM INVERSA",
        "COLETA EXISTENTE", None, "Cliente", "DOCUMENTO CLIENTE", "Município Destino", "UF Destino",
    ])
    workbook.active.append(["59123456000199", "123", "456", None, None, "Cliente", documento, "São José", "sc"])
    workbook.save(source)
    processar_planilha_transporte(transporte, source, target)
    with io.BytesIO(target.read_bytes()) as result:
        assert load_workbook(result).active["AG2"].value == "OK"
    transporte.client.get.assert_called_once()
    assert transporte.client.get.call_args.kwargs["params"]["emit"] == normalizado
    transporte.client.post.assert_called_once()
    payload = transporte.client.post.call_args.args[1]
    assert payload["f35"] == normalizado and payload["f48"] == "59123456000199"
    assert payload["cid_col"] == "São  José/SC"


@pytest.mark.parametrize(("localidade_xml", "cgc_xml", "erro"), [
    ("<cid>Curitiba</cid><uf>PR</uf>", "", "divergente"),
    ("<cid>Curitiba</cid><uf>PR</uf>", "<cgc>012.345.678-90</cgc>", None),
    ("<cid>São José</cid><uf>SC</uf>", "<cgc>999.999.999-99</cgc>", "documento retornado"),
    ("<cid>São José</cid><uf>SC</uf>", "<cgc>123</cgc>", "documento retornado"),
    ("<cid>São José</cid><uf>SC</uf>", "<cgc>01234567890</cgc><cgc>123</cgc>", "ambíguo"),
    ("<cid>Curitiba</cid><uf>PR</uf><cidade_uf>São José/SC</cidade_uf>", "<cgc>01234567890</cgc>", "conflitante"),
    ("<uf>PR</uf>", "<cgc>01234567890</cgc>", "ausente"),
    ("<cid>São José</cid>", "", "ausente"),
    ("<cid>012.345.678-90</cid><uf>PR</uf>", "", "divergente"),
])
def test_transporte_confirma_identidade_antes_de_aceitar_localidade_divergente(transporte, localidade_xml, cgc_xml, erro):
    transporte.consultar_lista_clientes.return_value = []
    transporte.client.get.return_value.text = (
        f"<cadastro><nome>Cliente</nome>{localidade_xml}{cgc_xml}"
        "<ende>Rua Teste</ende><cep>00000000</cep><fil>FLN</fil></cadastro>"
    )
    if erro:
        with pytest.raises(ValueError, match=erro) as failure:
            executar_transporte(transporte, "012.345.678-90")
        message = str(failure.value)
        if erro != "ambíguo":
            assert "Planilha: SAO JOSE/SC" in message
            assert "Cadastro do remetente:" in message
        if erro == "divergente":
            assert any(found in message for found in ("CURITIBA/PR", "inválido/PR"))
        assert "012.345.678-90" not in message and "99999999999" not in message
        transporte.client.post.assert_not_called()
    else:
        assert executar_transporte(transporte, "012.345.678-90")["sucesso"]
        transporte.client.post.assert_called_once()
        assert transporte.client.post.call_args.args[1]["cid_col"] == "Curitiba"


@pytest.mark.parametrize(("falhas", "aviso"), [(10, "Nenhuma coleta gerada"), (9, "Resultado parcial"), (0, "")])
def test_handler_transporte_relata_resultado_operacional_sem_perder_planilha(monkeypatch, falhas, aviso):
    input_data = io.BytesIO()
    workbook = Workbook()
    workbook.active.append([
        "CNPJ_DESTINATARIO", "NUMERO DO TRANSPORTE", "ORDEM DE VENDA / ORDEM INVERSA",
        "COLETA EXISTENTE", None, "Cliente", "DOCUMENTO CLIENTE", "Município Destino", "UF Destino",
    ])
    for n in range(10):
        workbook.active.append(["59123456000199", str(n + 1), "456", None, None, "Cliente", "01234567890", "São José", "SC"])
    workbook.save(input_data)
    lease = Mock()
    client = Mock()
    client.acquire_operation.return_value = lease
    monkeypatch.setattr(ssw_tasks, "_authenticated_client", lambda _: client)
    operation = Mock()
    operation.salvar_coleta_transporte.side_effect = (
        [ValueError("Cadastro divergente")] * falhas + [{"sucesso": True, "coleta": "789"}] * (10 - falhas)
    )
    monkeypatch.setattr("operations.op001.coleta.OP001Coleta", lambda _: operation)
    result = ssw_tasks._op001({
        "dominio": "ROD", "usuario": "alice", "unidade": "CWB", "session_binding": "a" * 48,
        "filename": "entrada.xlsx", "workbook_base64": base64.b64encode(input_data.getvalue()).decode(),
    }, ExecutionContext(lambda *_: None), task=ssw_tasks.TASK_OP001_TRANSPORTE)
    assert result["success"] is (falhas == 0)
    assert result["operational_warning"].startswith(aviso)
    with io.BytesIO(base64.b64decode(result["workbook_base64"])) as output:
        sheet = load_workbook(output).active
        assert [sheet[f"AG{i}"].value for i in range(2, 12)] == ["ERRO"] * falhas + ["OK"] * (10 - falhas)
    lease.release.assert_called_once()


def test_transporte_documento_incompleto_e_falha_de_busca_nao_sao_fallbacks(transporte):
    with pytest.raises(ValueError, match="DOCUMENTO CLIENTE inválido"):
        executar_transporte(transporte, "123")
    transporte.consultar_lista_clientes.side_effect = Timeout("falha na consulta")
    with pytest.raises(Timeout):
        executar_transporte(transporte, "012.345.678-90")
    transporte.client.get.assert_not_called()
    transporte.client.post.assert_not_called()


def test_transporte_lista_de_cadastros_incompleta_nao_cruza_identidades():
    client = Mock()
    client.get.return_value.text = "<cgc>00000000000000</cgc><nome>A</nome><nome>B</nome><cidade>São José / SC</cidade>"
    with pytest.raises(ValueError, match="lista de cadastros incompleta"):
        executar_transporte(OP001Coleta(client), "012.345.678-90")
    client.get.assert_called_once()
    client.post.assert_not_called()


@pytest.mark.parametrize("coluna", [False, True])
def test_transporte_planilha_sem_documento_preserva_fluxo_convencional(tmp_path, transporte, coluna):
    transporte.consultar_lista_clientes.return_value = [{"cnpj": "01234567000189", "cidade": "São José / SC"}]
    source, target = tmp_path / "entrada.xlsx", tmp_path / "resultado.xlsx"
    workbook = Workbook()
    headers = ["CLIENTE", "MUNICIPIO DESTINO", "UF DESTINO", "COLETA EXISTENTE",
               "NUMERO DO TRANSPORTE", "ORDEM DE VENDA / ORDEM INVERSA", "CNPJ DESTINATARIO"]
    if coluna:
        headers.append("DOCUMENTO CLIENTE")
    workbook.active.append(headers)
    workbook.active.append(["Cliente", "São José", "SC", None, "123", "456", "00000000000000"])
    workbook.save(source)
    processar_planilha_transporte(transporte, source, target)
    assert load_workbook(target).active["AG2"].value == "OK"
    assert transporte.client.get.call_args.kwargs["params"]["emit"] == "01234567000189"
    transporte.client.post.assert_called_once()


def test_transporte_timeout_apos_busca_por_documento_nao_repete_envio(transporte):
    transporte.consultar_lista_clientes.return_value = []
    transporte.client.post.side_effect = Timeout("resultado desconhecido")
    with pytest.raises(SSWUncertainResultError, match="Confira o SSW"):
        executar_transporte(transporte, "012.345.678-90")
    transporte.client.get.assert_called_once()
    transporte.client.post.assert_called_once()


def test_transporte_planilha_recusa_colunas_de_documento_ambiguas(tmp_path):
    source = tmp_path / "entrada.xlsx"
    workbook = Workbook()
    workbook.active.append(["CNPJ DESTINATARIO", "NUMERO DO TRANSPORTE", "ORDEM DE VENDA / ORDEM INVERSA",
                             "CLIENTE", "MUNICIPIO DESTINO", "UF DESTINO", "DOCUMENTO CLIENTE", "DOCUMENTO CLIENTE"])
    workbook.save(source)
    operation = Mock()
    with pytest.raises(ValueError, match="apenas uma coluna"):
        processar_planilha_transporte(operation, source, tmp_path / "saida.xlsx")
    operation.salvar_coleta_transporte.assert_not_called()


@pytest.mark.parametrize("failure", [ValueError("falha parcial"), SSWUncertainResultError("resultado incerto")])
def test_transporte_batch_preserves_successes_and_stops_on_uncertain_result(tmp_path, failure):
    source, result = tmp_path / "entrada.xlsx", tmp_path / "resultado.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["CLIENTE", "MUNICIPIO DESTINO", "UF DESTINO", "COLETA EXISTENTE",
                  "NUMERO DO TRANSPORTE", "ORDEM DE VENDA / ORDEM INVERSA", "CNPJ DESTINATARIO", "DOCUMENTO CLIENTE"])
    for index in range(1, 5):
        sheet.append(["Cliente", "Curitiba", "PR", "123" if index == 1 else None,
                      str(index), f"ordem-{index}", "01234567000100", f"0000000000{index}"])
    workbook.save(source)
    operation = Mock(side_effect=[{"coleta": "456", "sucesso": True}, failure, {"coleta": "789", "sucesso": True}])
    if isinstance(failure, SSWUncertainResultError):
        with pytest.raises(SSWUncertainResultError):
            processar_planilha_transporte(SimpleNamespace(salvar_coleta_transporte=operation), source, result)
    else:
        processar_planilha_transporte(SimpleNamespace(salvar_coleta_transporte=operation), source, result)
    with io.BytesIO(result.read_bytes()) as data:
        processed = load_workbook(data).active
    assert (processed["D2"].value, processed["D3"].value) == ("123", "456")
    assert [call.kwargs["documento_cliente"] for call in operation.call_args_list] == (
        ["00000000002", "00000000003"] if isinstance(failure, SSWUncertainResultError)
        else ["00000000002", "00000000003", "00000000004"]
    )
    if isinstance(failure, ValueError):
        assert (processed["AG4"].value, processed["D5"].value) == ("ERRO", "789")
    else:
        assert processed["D5"].value is None


def main() -> None:
    client = SSWClient()

    client.login()
    client.open_menu()

    op001 = OP001Coleta(client)
    op001.open(unidade="CWB")

    arquivo_saida = processar_planilha_transporte(
        op001=op001,
        input_file=Path("data/coletas_transporte_teste.xlsx"),
        output_file=Path("downloads/coletas_transporte_processadas.xlsx"),
    )

    print(f"Planilha processada: {arquivo_saida}")


if __name__ == "__main__":
    main()
