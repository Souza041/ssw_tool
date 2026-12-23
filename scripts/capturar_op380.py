"""Captura passiva para diagnóstico manual da OP380 no Windows."""

import asyncio
import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
from playwright.async_api import async_playwright

from modules.local_agent.desktop_prefs import load as load_desktop_prefs
from modules.local_agent.windows_credentials import (
    DEFAULT_PROXY_SERVER, default_config_path, protect_token, read_proxy_credentials, unprotect_token,
)
from ssw.browser_transport import LOGIN_PATH, _browser_launch_options, _load_playwright_proxy, _validated_playwright_proxy


HOST = 'tms.ssw.inf.br'
ORIGIN = f'https://{HOST}'
ENDPOINTS = {'/bin/ssw1155', '/bin/menu01'}
# Página vazia que o SSW abre no popup da grade; só estado HTTP e tempo são registrados.
POPUP_PATH = '/blank.html'
SCRIPT_NAMES = ('ssw1155', 'srcore', 'ssw', 'lookup')
STATIC_SCRIPT_PATH = re.compile(r'/scripts/(ssw1155|srcore|ssw|lookup)(?:_[0-9]{1,12})?\.js')
MAX_SCRIPT_BYTES = 2 * 1024 * 1024
SCRIPT_TYPES = {'application/javascript', 'application/x-javascript', 'text/javascript'}
DIAGNOSTICS = Path(__file__).resolve().parents[1] / 'diagnostics' / 'op380'
MEDIA_TYPES = {'application/json', 'application/x-www-form-urlencoded', 'application/xml',
               'application/octet-stream', 'multipart/form-data', 'text/html', 'text/plain', 'text/xml'} | SCRIPT_TYPES


def proxy_config():
    config = default_config_path()
    if config.is_file():
        if load_desktop_prefs()['ssw_connection'] == 'direct':
            return None
        runtime = config.with_name('runtime.env')
        values = dotenv_values(runtime, encoding='utf-8-sig', interpolate=False) if runtime.is_file() else {}
        server = (values.get('PROXY_SERVER') or os.getenv('PROXY_SERVER', '')).strip() or DEFAULT_PROXY_SERVER
        credentials = read_proxy_credentials(server)
        if not credentials:
            raise RuntimeError('Credenciais do proxy indisponíveis. Use Configurar proxy no agente.')
        return _validated_playwright_proxy(server, *credentials)
    return _load_playwright_proxy()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def media_type(headers):
    value = headers.get('content-type', '').split(';', 1)[0].strip().lower()
    return value if value in MEDIA_TYPES else 'application/octet-stream'


class Capture:
    def __init__(self, folder, *, origin=ORIGIN, static_scripts=False):
        self.folder = folder
        self.origin = urlsplit(origin)
        self.requests = {}
        self.reading = {}
        self.entries = []
        self.static_scripts = static_scripts
        self.captured_scripts = set()
        folder.mkdir(parents=True, exist_ok=False)

    def hook(self, context):
        context.on('request', self.request)
        context.on('response', self.response)
        context.on('requestfinished', self.finished)
        context.on('requestfailed', self.failed)

    def append(self, filename, data):
        with (self.folder / filename).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(data, ensure_ascii=True) + '\n')
            if filename.endswith('.dpapi.jsonl'):
                stream.flush()
                os.fsync(stream.fileno())

    def event(self, entry, name, **details):
        self.append('eventos.jsonl', {'id': entry['_id'], 'event': name, 'at': utc_now(), **details})

    def error(self, entry, stage, reason):
        entry.setdefault('_captureErrors', {})[stage] = reason
        self.event(entry, 'erro_captura', stage=stage, reason=reason)
        print(f"Captura {entry['_id']} ({stage}): {reason}", flush=True)

    def body(self, entry, stage, content):
        # O arquivo protegido preserva os bytes exatos. Nenhum corpo, cabeçalho,
        # query string ou origem de redirecionamento entra nos arquivos compartilháveis.
        protected = protect_token(base64.b64encode(content).decode('ascii'))
        filename = 'scripts-privados.dpapi.jsonl' if stage == 'static_script' else 'corpos-privados.dpapi.jsonl'
        self.append(filename, {'id': entry['_id'], 'stage': stage, 'dpapi': protected})
        self.event(entry, stage, bytes=len(content))

    def request(self, request):
        url = urlsplit(request.url)
        if (url.scheme, url.hostname, url.port) != (self.origin.scheme, self.origin.hostname, self.origin.port):
            return
        if self.static_scripts:
            if request.method != 'GET' or not STATIC_SCRIPT_PATH.fullmatch(url.path):
                return
            path = url.path
        else:
            path = url.path if url.path in ENDPOINTS or url.path == POPUP_PATH else '/[oculto]'
        method = request.method if request.method in {'GET', 'POST', 'HEAD', 'OPTIONS', 'PUT', 'PATCH', 'DELETE'} else 'OTHER'
        entry = {
            '_id': len(self.entries) + 1, 'startedDateTime': utc_now(), 'time': 0,
            'request': {'method': method, 'url': f'{self.origin.scheme}://{self.origin.netloc}{path}', 'httpVersion': '',
                        'cookies': [], 'headers': [], 'queryString': [], 'headersSize': -1, 'bodySize': -1},
            'response': {'status': 0, 'statusText': '', 'httpVersion': '', 'cookies': [], 'headers': [],
                         'content': {'size': 0, 'mimeType': 'application/octet-stream'}, 'redirectURL': '',
                         'headersSize': -1, 'bodySize': -1},
            'cache': {}, 'timings': {'send': 0, 'wait': 0, 'receive': 0},
        }
        self.requests[request] = (entry, time.monotonic())
        self.entries.append(entry)
        self.event(entry, 'request', method=method, url=entry['request']['url'])
        if path in ENDPOINTS and method == 'POST':
            try:
                content = request.post_data_buffer
                if content is None:
                    self.error(entry, 'request_body', 'corpo_indisponivel')
                    return
                entry['request'].update(bodySize=len(content), postData={'mimeType': media_type(request.headers)})
                self.body(entry, 'request_body', content)
            except Exception as exc:
                self.error(entry, 'request_body', type(exc).__name__)

    def response(self, response):
        request = response.request
        if request not in self.requests:
            return
        entry, _ = self.requests[request]
        entry['response']['status'] = response.status
        entry['response']['content']['mimeType'] = media_type(response.headers)
        self.event(entry, 'response', status=response.status, media_type=entry['response']['content']['mimeType'])
        path = urlsplit(request.url).path
        if self.static_scripts:
            if response.status != 200:
                self.error(entry, 'static_script', 'resposta_sem_corpo_utilizavel')
                return
            task = asyncio.create_task(self.static_body(entry, response, path))
        elif path in ENDPOINTS and request.method == 'POST':
            task = asyncio.create_task(self.response_body(entry, response))
        else:
            return
        self.reading[task] = entry
        task.add_done_callback(lambda finished: self.reading.pop(finished, None))

    async def response_body(self, entry, response):
        try:
            content = await response.body()
            entry['response']['content']['size'] = len(content)
            self.body(entry, 'response_body', content)
        except Exception as exc:
            self.error(entry, 'response_body', type(exc).__name__)

    async def static_body(self, entry, response, path):
        try:
            headers = response.headers
            encoding_type = headers.get('content-type', '').split(';', 1)[0].strip().lower()
            declared = headers.get('content-length', '')
            if encoding_type not in SCRIPT_TYPES or (declared.isdecimal() and int(declared) > MAX_SCRIPT_BYTES):
                self.error(entry, 'static_script', 'tipo_ou_tamanho_invalido')
                return
            content = await response.body()
            if not content or len(content) > MAX_SCRIPT_BYTES:
                self.error(entry, 'static_script', 'tamanho_invalido')
                return
            # Like the existing request bodies, keep the raw response private.
            self.body(entry, 'static_script', content)
            self.event(entry, 'static_script_hash', path=path, sha256=sha256(content).hexdigest())
            self.captured_scripts.add(STATIC_SCRIPT_PATH.fullmatch(path)[1])
            print(f'Script capturado: {Path(path).name} ({len(content)} bytes).', flush=True)
        except Exception as exc:
            self.error(entry, 'static_script', type(exc).__name__)

    def finished(self, request):
        self.complete(request, 'requestfinished')

    def failed(self, request):
        self.complete(request, 'requestfailed')

    def complete(self, request, stage):
        if request not in self.requests:
            return
        entry, started = self.requests.pop(request)
        entry['time'] = round((time.monotonic() - started) * 1000, 3)
        entry['timings']['wait'] = entry['time']
        self.event(entry, stage, elapsed_ms=entry['time'])
        if stage == 'requestfailed':
            self.error(entry, stage, 'requisicao_interrompida')

    async def save(self):
        if self.reading:
            _, unfinished = await asyncio.wait(tuple(self.reading), timeout=1)
            for task in unfinished:
                stage = 'static_script' if self.static_scripts else 'response_body'
                self.error(self.reading[task], stage, 'leitura_pendente_no_encerramento')
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        for request, (entry, _) in self.requests.items():
            self.error(entry, 'encerramento', 'requisicao_pendente')
        har = {'log': {'version': '1.2', 'creator': {'name': 'Nexus OP380', 'version': '1'}, 'entries': self.entries}}
        (self.folder / 'trafego-sanitizado.har').write_text(json.dumps(har, indent=2), encoding='utf-8')
        if self.static_scripts:
            missing = [name for name in SCRIPT_NAMES if name not in self.captured_scripts]
            print('Scripts ainda não capturados: ' + ', '.join(missing) if missing else
                  'As quatro famílias de scripts foram capturadas.', flush=True)


async def run(*, static_scripts=False):
    # Keep protocol and socket debugging out of the Playwright child processes.
    for name in ('DEBUG', 'PWDEBUG', 'NODE_DEBUG', 'NODE_DEBUG_NATIVE', 'SSLKEYLOGFILE'):
        os.environ.pop(name, None)
    proxy = proxy_config()
    folder = DIAGNOSTICS / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    capture = Capture(folder, static_scripts=static_scripts)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**_browser_launch_options(proxy))
        try:
            closed = asyncio.Event()
            browser.on('disconnected', lambda: closed.set())
            context = await browser.new_context()
            capture.hook(context)
            page = await context.new_page()
            print(f'Capturando em {folder}. Navegue e autentique-se manualmente. Ctrl+C encerra a captura.', flush=True)
            if static_scripts:
                print('Fechar o Chromium também encerra a captura.', flush=True)
            try:
                response = await page.goto(ORIGIN + LOGIN_PATH, wait_until='commit')
                if static_scripts and response:
                    print(f'Página inicial do SSW: HTTP {response.status}.', flush=True)
            except Exception as exc:
                if not static_scripts:
                    raise
                print(f'Abertura do login SSW: {type(exc).__name__}. Confira a navegação no Chromium.', flush=True)
            await closed.wait()
        finally:
            try:
                await capture.save()
            finally:
                if browser.is_connected():
                    await browser.close()


def extract_scripts(folder):
    folder = folder.resolve(strict=True)
    if folder.parent != DIAGNOSTICS.resolve():
        raise ValueError('Use um subdiretório de captura da OP380.')
    events = {}
    with (folder / 'eventos.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            entry = json.loads(line)
            if (entry.get('event') == 'static_script_hash'
                    and STATIC_SCRIPT_PATH.fullmatch(entry.get('path', ''))):
                events[entry['id']] = entry
    scripts = {}
    with (folder / 'scripts-privados.dpapi.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            entry = json.loads(line)
            event = events.pop(entry['id'])
            raw = base64.b64decode(unprotect_token(entry['dpapi']), validate=True)
            name = Path(event['path']).name
            if (not raw or len(raw) > MAX_SCRIPT_BYTES or sha256(raw).hexdigest() != event['sha256']
                    or (name in scripts and scripts[name] != raw)):
                raise ValueError('Hash inválido ou versões diferentes do mesmo recurso.')
            scripts[name] = raw
    if events or not scripts:
        raise ValueError('Captura de scripts incompleta.')
    out = folder / 'scripts-privados'
    out.mkdir()
    for name, content in scripts.items():
        (out / name).write_bytes(content)
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recursos-estaticos', action='store_true', help='Captura os scripts OP380 carregados na navegação manual.')
    parser.add_argument('--extrair-scripts', type=Path, help='Extrai somente os scripts DPAPI de uma captura para análise offline.')
    args = parser.parse_args()
    try:
        if args.extrair_scripts:
            print(f'Scripts privados para análise offline: {extract_scripts(args.extrair_scripts)}')
        else:
            asyncio.run(run(static_scripts=args.recursos_estaticos))
    except KeyboardInterrupt:
        print('Captura encerrada.')
    except Exception as exc:
        raise SystemExit(f'Captura interrompida: {type(exc).__name__}. Confira a configuração do navegador e do proxy.') from None
