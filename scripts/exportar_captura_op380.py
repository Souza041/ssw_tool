"""Exporta uma captura OP380 local usando regras explícitas por corpo e formato."""

import argparse
import base64
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote_plus, unquote_to_bytes
import xml.etree.ElementTree as ET

from modules.local_agent.windows_credentials import unprotect_token


TARGET = 'https://tms.ssw.inf.br/bin/ssw1155'
ROOT = Path(__file__).resolve().parents[1] / 'diagnostics' / 'op380'
ENCODINGS = ('utf-8', 'cp1252', 'iso-8859-1', 'utf-16', 'utf-16-le', 'utf-16-be')
KINDS = {
    'inteiro': r'[+-]?[0-9]{1,18}',
    'decimal': r'[+-]?[0-9]{1,18}(?:[.,][0-9]{1,8}|(?:[.,][0-9]{3}){1,5}[.,][0-9]{1,8})?',
    'data': r'(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}/[0-9]{2}/[0-9]{4})',
    'competencia': r'(?:[0-9]{4}-[0-9]{2}|[0-9]{2}/[0-9]{4})',
    'moeda_op380': r'-?(?:[0-9]{0,12}|[0-9]{1,3}(?:\.[0-9]{3}){1,3}),[0-9]{2}',
}
SAFE_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.:-]{0,63}\Z', re.ASCII)
SENSITIVE = re.compile(r'auth|credencial|credential|cookie|token|sess|senha|passw|secret|login|'
                       r'usuario|username|captcha|apikey|accesskey|bearer|csrf|xsrf|jwt|'
                       r'^(?:sid|uid|pwd|user|pass|key|iduser|userid|usu|sen|s3val)$')


class UnsafeBody(ValueError):
    pass


class Pairs(list):
    """Distingue objetos JSON de listas e mantém ordem e chaves repetidas."""


def safe_name(name):
    return bool(SAFE_NAME.fullmatch(name) and not SENSITIVE.search(re.sub('[^a-z0-9]', '', name.lower())))


def allowed(value, rule):
    if isinstance(rule, list):
        return type(value) is str and value in rule
    if type(value) is not str or not isinstance(rule, str):
        return False
    if rule.endswith('?') and value == '':
        return rule[:-1] in KINDS
    pattern = KINDS.get(rule.removesuffix('?'))
    return bool(pattern and re.fullmatch(pattern, value, re.ASCII))


def scrub_xml(text, rules):
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.I):
        raise UnsafeBody
    original = ET.fromstring(text)
    if not safe_name(original.tag):
        raise UnsafeBody
    blocked = 0

    def scrub(node, path):
        nonlocal blocked
        clean = ET.Element(node.tag)
        for name, value in node.attrib.items():
            if safe_name(name) and allowed(value, rules.get(f'{path}/@{name}')):
                clean.set(name, value)
            else:
                blocked += 1
        if node.text and node.text.strip():
            if allowed(node.text, rules.get(path)):
                clean.text = node.text
            else:
                blocked += 1
        for child in node:
            child_path = f'{path}/{child.tag}'
            if safe_name(child.tag) and any(key == child_path or key.startswith(child_path + '/') for key in rules):
                clean.append(scrub(child, child_path))
            else:
                blocked += 1
            if child.tail and child.tail.strip():
                blocked += 1
        return clean

    if not any(key == '/' + original.tag or key.startswith('/' + original.tag + '/') for key in rules):
        raise UnsafeBody
    clean = scrub(original, '/' + original.tag)
    return ET.tostring(clean, encoding='unicode'), blocked


def scrub_json(text, rules):
    blocked = 0

    def invalid(_value):
        raise UnsafeBody

    def scrub(value, path):
        nonlocal blocked
        if isinstance(value, Pairs):
            fields = []
            for name, item in value:
                child = f'{path}/{name}'
                if safe_name(name) and any(key == child or key.startswith(child + '/') for key in rules):
                    try:
                        fields.append({'nome': name, 'valor': scrub(item, child)})
                        continue
                    except UnsafeBody:
                        pass
                blocked += 1
            return {'objeto': fields}
        if type(value) is list:
            items = []
            for item in value:
                try:
                    items.append(scrub(item, path + '/*'))
                except UnsafeBody:
                    blocked += 1
            return {'lista': items}
        if type(value) is tuple and allowed(value[0], rules.get(path)):
            return {'numero': value[0]}
        if allowed(value, rules.get(path)):
            return {'texto': value}
        raise UnsafeBody

    parsed = json.loads(text, object_pairs_hook=Pairs, parse_int=lambda value: (value,),
                        parse_float=lambda value: (value,), parse_constant=invalid)
    clean = scrub(parsed, '')
    return clean, blocked


def form_component(raw, encoding):
    if re.search(br'%(?![0-9a-fA-F]{2})', raw):
        raise UnsafeBody
    return unquote_to_bytes(raw.replace(b'+', b' ')).decode(encoding)


def op380_rows(action):
    command, *records = action.split('|')
    if command != 'SRENV' or not records:
        raise UnsafeBody
    rows = [record.split('@') for record in records]
    if any(len(row) != 13 or not re.fullmatch(r'[0-9]{4}', row[0])
           or not all(allowed(cell, 'moeda_op380?') for cell in row[1:]) for row in rows):
        raise UnsafeBody
    if len({row[0] for row in rows}) != len(rows):
        raise UnsafeBody
    return rows


def op380_anonymous_fields(segments, encoding, rules):
    if rules.get('anonimos') != 'moeda_op380' or rules.get('form', {}).get('act') != 'acao_op380':
        return set()
    actions = [value for key, _, value in segments if key == b'act']
    indices = [index for index, (key, equal, _) in enumerate(segments) if not key and equal]
    if len(actions) != 1 or not indices:
        return set()
    first, last = indices[0], indices[-1]
    if (first == 0 or last + 1 == len(segments) or len(indices) != last - first + 1
            or segments[first - 1][0] != b'tot_dez' or segments[last + 1][0] != b'seq_orcamento'):
        return set()
    try:
        rows = op380_rows(form_component(actions[0], encoding))
        anonymous = [form_component(segments[index][2], encoding) for index in indices]
    except (UnsafeBody, UnicodeError):
        return set()
    if not all(allowed(value, 'moeda_op380') for value in anonymous):
        return set()

    def money(value):
        return Decimal(value.replace('.', '').replace(',', '.') or '0')

    grid = [money(cell) for row in rows if any(row[1:]) for cell in row[1:]]
    return set(indices) if [money(value) for value in anonymous] == grid else set()


def scrub_form(raw, encoding, rules):
    if encoding.startswith('utf-16'):
        raise UnsafeBody
    params, serialized, blocked = [], [], 0
    segments = [segment.partition(b'=') for segment in raw.split(b'&') if segment]
    anonymous = op380_anonymous_fields(segments, encoding, rules)
    for index, (key, equal, wire_value) in enumerate(segments):
        try:
            name = form_component(key, encoding)
            if index not in anonymous and (not safe_name(name) or name not in rules.get('form', {})):
                raise UnsafeBody
            value = form_component(wire_value, encoding)
            rule = rules['form'][name] if index not in anonymous else 'moeda_op380'
            wire = key + equal + wire_value
            if rule == 'xml':
                value, omitted = scrub_xml(value, rules.get('xml', {}))
                blocked += omitted
                wire = key + b'=' + quote_plus(value, encoding=encoding).encode('ascii')
            elif rule == 'acao_op380' and name == 'act':
                if value != 'ENV':
                    op380_rows(value)
            elif not allowed(value, rule):
                raise UnsafeBody
            serialized.append(wire)
            params.append({'nome': name, 'valor': value, 'tem_igual': bool(equal)})
        except (UnsafeBody, UnicodeError, ET.ParseError, RecursionError):
            blocked += 1
    return {'parametros': params, 'serializado_base64': base64.b64encode(b'&'.join(serialized)).decode('ascii')}, blocked


def sanitize(raw, mime, encoding, rules):
    if not raw:
        return {'estado': 'vazio', 'bytes': 0}
    try:
        text = raw.decode(encoding)
        generic = mime in {'', 'text/plain', 'application/octet-stream'}
        if generic and allowed(text, rules.get('texto')):
            fmt, content, blocked = 'texto', text, 0
        elif mime == 'text/html' and rules.get('html_xml_op380') is True:
            chunks = re.findall(r'<xml\s+id=["\']xmlsr["\']\s*>(.*?)</xml\s*>', text, re.S | re.I)
            if len(chunks) != 1:
                raise UnsafeBody
            cleaned, blocked = scrub_xml(chunks[0].strip(), rules.get('xml', {}))
            fmt, content = 'html_grade_xml', {'xml': cleaned}
        elif mime in {'application/xml', 'text/xml'} or (generic and rules.get('xml') and text.lstrip().startswith('<')):
            declaration = re.match(r'^\s*<\?xml[^>]*encoding\s*=\s*[\'"]([^\'"]+)', text, re.I)
            if declaration and declaration[1].lower() not in {encoding, 'windows-1252' if encoding == 'cp1252' else encoding}:
                raise UnsafeBody
            fmt = 'xml'
            cleaned, blocked = scrub_xml(text, rules.get('xml', {}))
            header = f'<?xml version="1.0" encoding="{encoding}"?>' if declaration else ''
            serialized = (header + cleaned).encode(encoding, errors='xmlcharrefreplace')
            content = {'xml': cleaned, 'serializado_base64': base64.b64encode(serialized).decode('ascii')}
        elif mime == 'application/json' or (generic and rules.get('json') and text.lstrip().startswith(('{', '['))):
            fmt = 'json'
            content, blocked = scrub_json(text, rules.get('json', {}))
        elif mime == 'application/x-www-form-urlencoded' or (generic and rules.get('form') and b'=' in raw):
            fmt = 'form'
            content, blocked = scrub_form(raw, encoding, rules)
        else:
            raise UnsafeBody
    except (ValueError, ET.ParseError, RecursionError):
        return {'estado': 'bloqueado', 'bytes': len(raw)}
    return {'estado': 'sanitizado', 'bytes': len(raw), 'formato': fmt, 'encoding': encoding,
            'campos_omitidos': blocked, 'conteudo': content}


def records(file):
    with file.open(encoding='utf-8') as stream:
        for line in stream:
            entry = json.loads(line)
            if not isinstance(entry, dict) or type(entry.get('id')) is not int or entry['id'] < 1:
                raise ValueError
            yield entry


def export(folder, rules, encoding, *, decrypt=unprotect_token):
    requests, details = {}, {}
    for event in records(folder / 'eventos.jsonl'):
        identifier = event['id']
        stage = event.get('event')
        if stage == 'request':
            if identifier in requests:
                raise ValueError
            requests[identifier] = event.get('method') == 'POST' and event.get('url') == TARGET
        elif stage in ('request_body', 'response_body', 'response'):
            key = identifier, stage
            if key in details:
                raise ValueError
            details[key] = event

    har_path = folder / 'trafego-sanitizado.har'
    request_mime = {}
    if har_path.is_file():
        for entry in json.loads(har_path.read_text(encoding='utf-8'))['log']['entries']:
            identifier = entry['_id']
            if type(identifier) is int and requests.get(identifier) and entry['request']['url'] == TARGET:
                request_mime[identifier] = entry['request'].get('postData', {}).get('mimeType')

    mappings = {identifier: {'id': identifier, 'rota': '/bin/ssw1155', 'metodo': 'POST',
                             'requisicao': {'estado': 'indisponivel'}, 'resposta': {'estado': 'indisponivel'}}
                for identifier, eligible in requests.items() if eligible}
    seen = set()
    private = folder / 'corpos-privados.dpapi.jsonl'
    for entry in records(private) if private.is_file() else ():
        identifier, stage = entry['id'], entry.get('stage')
        if identifier not in mappings or stage not in ('request_body', 'response_body'):
            continue
        key = identifier, stage
        if key in seen:
            raise ValueError
        seen.add(key)
        raw = base64.b64decode(decrypt(entry['dpapi']), validate=True)
        size = details.get(key, {}).get('bytes')
        if size is not None and (type(size) is not int or size != len(raw)):
            raise ValueError
        request = stage == 'request_body'
        side = 'requisicao' if request else 'resposta'
        response = details.get((identifier, 'response'), {})
        mime = request_mime.get(identifier) if request else response.get('media_type')
        mappings[identifier][side] = sanitize(raw, mime or '', encoding, rules.get(side, {}))
    for identifier, mapping in mappings.items():
        status = details.get((identifier, 'response'), {}).get('status')
        if type(status) is int and 100 <= status <= 599:
            mapping['status_http'] = status
    return {'encoding_configurado': encoding, 'requisicoes': list(mappings.values())}


def write_output(path, data):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('captura', type=Path)
    parser.add_argument('--regras', required=True, type=Path, help='Arquivo JSON de campos e tipos explicitamente autorizados')
    parser.add_argument('--encoding', choices=ENCODINGS, default='utf-8')
    args = parser.parse_args()
    try:
        if os.name != 'nt':
            raise OSError
        rules = json.loads(args.regras.read_text(encoding='utf-8-sig'))
        result = export(args.captura, rules, args.encoding)
        ROOT.mkdir(parents=True, exist_ok=True)
        write_output(ROOT / 'op380-mapeamento.json', result)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, AttributeError):
        parser.exit(1, 'Exportação interrompida. Confira a captura, as regras e a conta Windows usada na gravação.\n')
    print(f"{len(result['requisicoes'])} requisição(ões) correlacionada(s). Arquivo: {ROOT / 'op380-mapeamento.json'}")


if __name__ == '__main__':
    main()
