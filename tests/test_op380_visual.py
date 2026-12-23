"""Fluxo Chromium com servidor e fila locais e transporte SSW simulado."""

import os
from pathlib import Path
import socket
from threading import Thread
import time
from unittest.mock import Mock

import pytest
import requests
import uvicorn
from fastapi import Request
from playwright.sync_api import sync_playwright

from modules.local_agent.config import ExecutorSettings, INDIVIDUAL_AGENT_VERSION
from modules.local_agent.executor import AgentClient, HandlerRegistry, LocalAgentExecutor
from modules.local_agent.repository import LocalAgentRepository
from modules.local_agent.ssw_tasks import register_ssw_handlers
from operations import op380 as protocol
from scripts import homologar_op380 as lab
from ssw import browser_transport
from tests.test_op380 import grid, workbook
from web.session_store import RemoteAuthenticatedClient, criar_sessao


@pytest.mark.skipif(os.getenv("NEXUS_OP380_CHROMIUM_TEST") != "1", reason="Requer Chromium e loopback local.")
def test_browser_import_selection_divergences_and_history(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "DATA", tmp_path)
    monkeypatch.setattr(lab, "DATABASE", tmp_path / "isolado.sqlite3")
    monkeypatch.setattr(lab, "CONFIG", tmp_path / "agente.json")
    # configure escreve apenas variáveis do processo. O teste restaura cada uma.
    before = dict(os.environ)
    lab.configure()
    configured = dict(os.environ)
    for key in configured.keys() - before.keys():
        os.environ.pop(key)
    for key, val in configured.items():
        if before.get(key) != val:
            if key in before:
                os.environ[key] = before[key]
            monkeypatch.setenv(key, val)

    app = lab.app()
    repo = LocalAgentRepository(lab.DATABASE)
    token = "sintetico-op380-" + "0" * 64
    ref = repo.request_enrollment(usuario="teste", machine_name="local", token=token, source="teste")
    repo.decide_enrollment(ref, approve=True, actor="fixture")
    agent = repo.collect_enrollment(ref, token=token, tasks=lab.TASKS)["agent_id"]
    binding = "l" * 48

    @app.get("/sessao-teste")
    def login(request: Request):
        request.session["ssw_session_id"] = criar_sessao(RemoteAuthenticatedClient("ROD", "teste", "CWB", binding, agent))
        return {"login": "simulado"}

    @app.get("/sessao-sem-permissao")
    def unauthorized(request: Request):
        ref = repo.request_enrollment(usuario="sem-permissao", machine_name="local", token="1" * 64, source="teste")
        repo.decide_enrollment(ref, approve=True, actor="fixture")
        other = repo.collect_enrollment(ref, token="1" * 64, tasks=("system.ping",))["agent_id"]
        request.session["ssw_session_id"] = criar_sessao(RemoteAuthenticatedClient("ROD", "sem-permissao", "CWB", binding, other))
        return {"login": "simulado"}

    monkeypatch.setattr(browser_transport, "browser_session_snapshot", lambda: [
        {"session_binding": binding, "state": "authenticated", "observed_unit": "CWB"}
    ])
    monkeypatch.setattr(browser_transport, "require_browser_session", lambda **_: Mock(observed_unit="CWB"))
    def reading(_client, unit, year):
        assert year == 2027 and unit in {"CWB", "GRU"}
        return grid() if unit == "CWB" else {**grid(), "rows": [["6000", "Outro", *([""] * 12), "6000"]]}
    query = Mock(side_effect=reading)
    monkeypatch.setattr(protocol, "consult", query)
    registry = HandlerRegistry()
    register_ssw_handlers(registry, supported_tasks={protocol.TASK})

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            with requests.Session() as session, sync_playwright() as playwright:
                session.trust_env = False
                if not Path(playwright.chromium.executable_path).is_file():
                    pytest.skip("Chromium Playwright indisponível.")
                client = AgentClient(ExecutorSettings(address, agent, token, 1, 3, True, True), session,
                                     agent_version=INDIVIDUAL_AGENT_VERSION)
                runner = LocalAgentExecutor(client, registry)
                assert not runner.run_once()  # Anúncio e sincronização no backend real.
                browser = playwright.chromium.launch()
                page = browser.new_page()
                page.goto(address + "/sessao-teste")
                page.goto(address)
                page.get_by_role("link", name="OP380 - Orçamento", exact=False).click()
                page.locator("#op380-year").fill("2027")
                page.locator("#op380-file").set_input_files({
                    "name": "orcamento.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "buffer": workbook(),
                })
                page.get_by_text("orcamento.xlsx · 2027", exact=False).wait_for()
                page.get_by_label("CWB", exact=True).check()
                page.get_by_label("GRU", exact=True).check()
                screenshots = os.getenv("NEXUS_OP380_SCREENSHOTS")
                if screenshots:
                    out = Path(screenshots)
                    out.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=out / "budget-center-importacao.png", full_page=True, animations="disabled")
                page.get_by_role("button", name="Importar e simular").click()
                for unit in ("CWB", "GRU"):
                    deadline = time.monotonic() + 12
                    while query.call_count < (1 if unit == "CWB" else 2) and time.monotonic() < deadline:
                        runner.run_once()
                        page.wait_for_timeout(120)
                page.locator("#budget-after").get_by_text("R$ 11,01", exact=True).wait_for()
                page.get_by_role("button", name="Divergências", exact=True).click()
                page.get_by_role("cell", name="Evento 5701 ausente no SSW com acréscimo previsto.").wait_for()
                page.get_by_text("Bloqueada: Evento 5701 ausente no SSW com acréscimo previsto.").wait_for()
                assert page.get_by_text("A gravação exige permissão financeira", exact=False).count() == 1
                assert [call.args[1] for call in query.call_args_list] == ["CWB", "GRU"]
                page.get_by_role("button", name="Matriz mensal").click()
                page.get_by_role("table").get_by_text("Total dos eventos filtrados").wait_for()
                page.locator("#budget-search").fill("placeholder que não existe")
                page.get_by_text("Nenhum registro para esta visualização.").wait_for()
                page.locator("#budget-search").clear()
                page.locator('[data-unit="CWB"]').click()
                page.get_by_role("button", name="Confirmar CWB").wait_for()
                page.get_by_role("button", name="Confirmar todas as prévias").wait_for()
                assert page.locator(".budget-confirm-card").count() == 2
                assert page.locator("#budget-page").evaluate("node => getComputedStyle(node.parentElement).justifyContent") == "center"
                if screenshots:
                    page.screenshot(path=out / "budget-center-desktop.png", full_page=True, animations="disabled")
                    page.locator("#nexus-theme-top").click()
                    assert page.locator("body").evaluate("node => node.classList.contains('nexus-dark')")
                    page.screenshot(path=out / "budget-center-desktop-escuro.png", full_page=True, animations="disabled")
                    page.set_viewport_size({"width":390, "height":844})
                    page.screenshot(path=out / "budget-center-mobile.png", full_page=True, animations="disabled")
                    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
                    assert page.locator("#nexus-sidebar").evaluate("node => node.getBoundingClientRect().right <= 0")
                    page.locator("#nexus-theme-top").click()
                    page.screenshot(path=out / "budget-center-mobile-claro.png", full_page=True, animations="disabled")
                page.get_by_role("button", name="Confirmar todas as prévias").click()
                page.locator('[data-unit="CWB"]').get_by_text("Prévia confirmada").wait_for()
                page.get_by_role("button", name="Histórico", exact=True).click()
                page.get_by_role("table").get_by_text("Prévia confirmada").wait_for()
                page.get_by_role("link", name="Importações").click()
                page.get_by_role("link", name="Exercício 2027", exact=False).wait_for()
                page.goto(address + "/sessao-sem-permissao")
                assert page.goto(address + "/op380").status == 403
                browser.close()
        finally:
            server.should_exit = True
            thread.join(10)
