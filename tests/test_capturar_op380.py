import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import async_playwright

from modules.local_agent.windows_credentials import unprotect_token
from scripts import capturar_op380
from scripts.capturar_op380 import Capture


@pytest.mark.skipif(os.name != 'nt', reason='Teste de integração com Windows DPAPI e Chromium')
@pytest.mark.parametrize('mode', ['fetch', 'navigation', 'short_response'])
def test_popup_post_and_short_response(tmp_path, mode):
    navigation = mode == 'navigation'
    payload = b'operation=save&token=private-token&payload=' + b'0' * 3312
    reply = (b'<script>window.close()</script><!--private-response-->'.ljust(64)
             if navigation else b'session=private-response&' + b'x' * 39)
    assert len(payload) == 3355
    assert len(reply) == 64

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == '/':
                content = b'<button onclick="window.open(\'/popup\')">Abrir</button>'
            elif self.path == '/popup' and navigation:
                content = (b'<form method="post" action="/bin/ssw1155?sid=private-query">'
                           b'<input name="operation" value="save"><input name="token" value="private-token">'
                           b'<input name="payload" value="' + b'0' * 3312 + b'"></form>'
                           b'<script>document.forms[0].submit()</script>')
            elif self.path == '/popup':
                content = (b"<script>fetch('/bin/ssw1155?sid=private-query',"
                           b"{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},"
                           b"body:'" + payload + b"'}).then(r=>r.text()).then(()=>"
                           + (b"window.close()" if mode == 'fetch' else b"setTimeout(()=>window.close(),500)")
                           + b")</script>")
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Set-Cookie', 'session=private-cookie; Path=/')
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            assert self.rfile.read(int(self.headers['Content-Length'])) == payload
            assert 'private-cookie' in self.headers['Cookie']
            self.send_response(200)
            self.send_header('Content-Type', 'text/html' if navigation else 'text/plain')
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    async def scenario(url, folder):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                context = await browser.new_context()
                capture = Capture(folder, origin=url)
                capture.hook(context)
                page = await context.new_page()
                await page.goto(url)
                async with page.expect_popup() as popup:
                    await page.get_by_role('button').click()
                window = await popup.value
                if not window.is_closed():
                    await window.wait_for_event('close', timeout=5000)
                await page.reload()
                await capture.save()
                await context.close()
            finally:
                await browser.close()

    with ThreadingHTTPServer(('127.0.0.1', 0), Server) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        folder = tmp_path / 'op380'
        try:
            asyncio.run(scenario(f'http://127.0.0.1:{server.server_port}', folder))
        finally:
            server.shutdown()
            thread.join()

    def lines(filename):
        return [json.loads(line) for line in (folder / filename).read_text().splitlines()]

    events = lines('eventos.jsonl')
    post = next(event for event in events if event.get('method') == 'POST')
    assert post['url'].endswith('/bin/ssw1155')
    assert any(event['id'] > post['id'] and event['event'] == 'request' for event in events)
    bodies = {item['stage']: base64.b64decode(unprotect_token(item['dpapi']))
              for item in lines('corpos-privados.dpapi.jsonl') if item['id'] == post['id']}
    assert bodies['request_body'] == payload
    har = json.loads((folder / 'trafego-sanitizado.har').read_text())
    entry = next(item for item in har['log']['entries'] if item['_id'] == post['id'])
    assert entry['response']['status'] == 200
    if mode == 'short_response' or 'response_body' in bodies:
        assert bodies['response_body'] == reply
        assert entry['response']['content']['size'] == 64
    else:
        assert entry['_captureErrors']['response_body'] in {'TargetClosedError', 'Error'}
        assert any(event['id'] == post['id'] and event.get('stage') == 'response_body'
                   for event in events if event['event'] == 'erro_captura')
    for file in folder.iterdir():
        assert b'private-' not in file.read_bytes()


def test_ignores_other_origins_and_does_not_store_sensitive_url_parts(tmp_path):
    capture = Capture(tmp_path / 'filtered')
    for url in ('https://tms.ssw.inf.br.example/bin/ssw1155', 'http://tms.ssw.inf.br/bin/ssw1155',
                'https://tms.ssw.inf.br:444/bin/ssw1155'):
        capture.request(SimpleNamespace(url=url))
    assert not list(capture.folder.iterdir())
    class Request:
        url = 'https://tms.ssw.inf.br/private-session?sid=private-session#private-session'
        method = 'GET'

    capture.request(Request())
    popup = Request()
    popup.url = 'https://tms.ssw.inf.br/blank.html?v=private-session'
    capture.request(popup)
    events = (capture.folder / 'eventos.jsonl').read_text()
    assert 'private-session' not in events and 'https://tms.ssw.inf.br/blank.html"' in events


@pytest.mark.skipif(os.name != 'nt', reason='Requer Windows DPAPI.')
def test_static_javascript_is_private_and_can_be_extracted_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(capturar_op380, 'DIAGNOSTICS', tmp_path)
    folder = tmp_path / 'capture'
    capture = Capture(folder, static_scripts=True)

    class Request:
        url = 'https://tms.ssw.inf.br/scripts/ssw1155_123456.js?sid=private-query'
        method = 'GET'

    raw = b'const example = "private-script";'

    async def response_body():
        return raw

    async def run():
        skipped = [
            SimpleNamespace(url='https://tms.ssw.inf.br/bin/menu01?session=private-session', method='POST'),
            SimpleNamespace(url='https://tms.ssw.inf.br/bin/ssw1155', method='POST'),
            SimpleNamespace(url='https://tms.ssw.inf.br/scripts/unrelated.js', method='GET'),
            SimpleNamespace(url='https://other.invalid/scripts/ssw1155_123456.js', method='GET'),
        ]
        for ignored in skipped:
            capture.request(ignored)
        assert not capture.entries
        request = Request()
        capture.request(request)
        capture.response(SimpleNamespace(request=request, status=200, body=response_body,
                                         headers={'content-type':'text/javascript', 'set-cookie':'private-cookie'}))
        capture.finished(request)
        await capture.save()

    asyncio.run(run())
    for file in folder.iterdir():
        assert b'private-' not in file.read_bytes()
    assert not (folder / 'corpos-privados.dpapi.jsonl').exists()
    assert (capturar_op380.extract_scripts(folder) / 'ssw1155_123456.js').read_bytes() == raw


@pytest.mark.parametrize('fail_navigation', [False, True])
def test_static_capture_opens_login_and_sanitizes_startup(tmp_path, monkeypatch, capsys, fail_navigation):
    monkeypatch.setattr(capturar_op380, 'DIAGNOSTICS', tmp_path)
    monkeypatch.setattr(capturar_op380, 'proxy_config',
                        lambda: {'server': 'http://fixture.invalid:3128', 'password': 'private-fixture'})
    monkeypatch.setenv('DEBUG', 'pw:protocol')
    monkeypatch.setenv('SSLKEYLOGFILE', str(tmp_path / 'tls-keys-test.log'))
    context = SimpleNamespace(on=Mock())
    browser = SimpleNamespace(on=Mock(), new_context=AsyncMock(return_value=context), is_connected=lambda: False)

    async def goto(url, *, wait_until):
        assert url == capturar_op380.ORIGIN + capturar_op380.LOGIN_PATH
        assert wait_until == 'commit'
        assert context.on.call_count == 4
        assert 'DEBUG' not in os.environ and 'SSLKEYLOGFILE' not in os.environ
        disconnect = browser.on.call_args.args[1]
        disconnect()
        if fail_navigation:
            raise RuntimeError('private-fixture')
        return SimpleNamespace(status=200)

    context.new_page = AsyncMock(return_value=SimpleNamespace(goto=goto))
    playwright = AsyncMock()
    playwright.__aenter__.return_value.chromium.launch.return_value = browser
    monkeypatch.setattr(capturar_op380, 'async_playwright', lambda: playwright)

    asyncio.run(capturar_op380.run(static_scripts=True))
    output = capsys.readouterr().out
    assert ('RuntimeError' if fail_navigation else 'HTTP 200') in output
    assert 'private-fixture' not in output and 'fixture.invalid' not in output
