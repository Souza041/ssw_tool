import base64
import json
import os

import pytest

from modules.local_agent.windows_credentials import protect_token
from scripts.exportar_captura_op380 import TARGET, export, sanitize, write_output


RULES = {
    'requisicao': {
        'form': {'act': ['alterar'], 'vl': 'decimal', 'dados': 'xml', 'unidade': ['São Paulo'],
                 'JSESSIONID': ['keep-no-secret'], 's3_val': ['keep-no-secret']},
        'xml': {'/lote/item/@seq': 'inteiro', '/lote/item/valor': 'decimal',
                '/lote/item/token': ['keep-no-secret']},
    },
    'resposta': {'json': {'/resultado': ['OK'], '/valores/*': 'decimal'}},
}


@pytest.mark.skipif(os.name != 'nt', reason='DPAPI do usuário Windows')
def test_correlates_real_dpapi_records_and_exports_only_approved_fields(tmp_path):
    body = (b'act=alterar&vl=001%2c20&JSESSIONID=keep-no-secret&unknown=hidden-value&'
            b'vl=-2%2E50&unidade=S%E3o+Paulo&s3_val=keep-no-secret&'
            b'dados=%3Clote%3E%3Citem%20seq%3D%2201%22%3E%3Cvalor%3E3%2C00%3C%2Fvalor%3E'
            b'%3Ctoken%3Ekeep-no-secret%3C%2Ftoken%3E%3C%2Fitem%3E%3C%2Flote%3E')
    response = b'{"resultado":"OK","valores":[4.00,"5,00"],"token":"hidden-value","resultado":"OK"}'

    def write_lines(name, entries):
        (tmp_path / name).write_text(''.join(json.dumps(entry) + '\n' for entry in entries), encoding='utf-8')

    events = [
        {'id': 1, 'event': 'request', 'method': 'POST', 'url': TARGET.replace('ssw1155', 'menu01')},
        {'id': 2, 'event': 'request', 'method': 'POST', 'url': TARGET},
        {'id': 3, 'event': 'request', 'method': 'POST', 'url': TARGET},
        {'id': 3, 'event': 'request_body', 'bytes': len(body)},
        {'id': 3, 'event': 'response', 'status': 200, 'media_type': 'application/json'},
        {'id': 3, 'event': 'response_body', 'bytes': len(response)},
    ]
    write_lines('eventos.jsonl', events)
    write_lines('corpos-privados.dpapi.jsonl', [
        {'id': 1, 'stage': 'request_body', 'dpapi': 'não deve ser aberto'},
        {'id': 3, 'stage': 'response_body', 'dpapi': protect_token(base64.b64encode(response).decode('ascii'))},
        {'id': 3, 'stage': 'request_body', 'dpapi': protect_token(base64.b64encode(body).decode('ascii'))},
    ])
    private = tmp_path / 'corpos-privados.dpapi.jsonl'
    original = private.read_bytes()
    result = export(tmp_path, RULES, 'cp1252')
    output = tmp_path / 'op380-mapeamento.json'
    write_output(output, result)
    assert private.read_bytes() == original
    missing, entry = result['requisicoes']
    assert missing['id'] == 2 and missing['resposta']['estado'] == 'indisponivel'
    assert entry['id'] == 3 and entry['status_http'] == 200
    request = entry['requisicao']['conteudo']
    assert [(param['nome'], param['valor']) for param in request['parametros']] == [
        ('act', 'alterar'), ('vl', '001,20'), ('vl', '-2.50'), ('unidade', 'São Paulo'),
        ('dados', '<lote><item seq="01"><valor>3,00</valor></item></lote>'),
    ]
    wire = base64.b64decode(request['serializado_base64'])
    assert wire.startswith(b'act=alterar&vl=001%2c20&vl=-2%2E50&unidade=S%E3o+Paulo&dados=')
    assert b'keep-no-secret' not in wire and b'hidden-value' not in wire
    reply = entry['resposta']['conteudo']['objeto']
    assert [item['nome'] for item in reply] == ['resultado', 'valores', 'resultado']
    assert reply[1]['valor']['lista'] == [{'numero': '4.00'}, {'texto': '5,00'}]
    exported = output.read_text(encoding='utf-8')
    assert all(text not in exported for text in ('keep-no-secret', 'hidden-value', 'unknown', 'JSESSIONID', 's3_val', 'dpapi'))


def test_blocks_opaque_responses_and_xml_entities():
    assert sanitize(b'<script>window.close()</script>', 'text/html', 'utf-8', {})['estado'] == 'bloqueado'
    assert sanitize(b'plain-secrets', 'text/plain', 'utf-8', {})['estado'] == 'bloqueado'
    malicious = b'<!DOCTYPE lote [<!ENTITY private SYSTEM "file:///example">]><lote>&private;</lote>'
    assert sanitize(malicious, 'application/xml', 'utf-8', {'xml': {'/lote': ['value']}})['estado'] == 'bloqueado'
    assert sanitize(b'OK', 'text/plain', 'utf-8', {'texto': ['OK']})['conteudo'] == 'OK'


def test_validates_xml_declaration_and_preserves_nested_order():
    raw = '<?xml version="1.0" encoding="windows-1252"?><lote><v>Ação</v><v>01</v><privado/></lote>'.encode('cp1252')
    rules = {'xml': {'/lote/v': ['Ação', '01']}}
    result = sanitize(raw, 'text/xml', 'cp1252', rules)
    assert result['campos_omitidos'] == 1
    wire = base64.b64decode(result['conteudo']['serializado_base64'])
    assert wire.endswith('<lote><v>Ação</v><v>01</v></lote>'.encode('cp1252'))
    assert sanitize(raw, 'text/xml', 'utf-8', rules)['estado'] == 'bloqueado'


def test_fails_closed_on_mismatched_body_size(tmp_path):
    (tmp_path / 'eventos.jsonl').write_text(
        json.dumps({'id': 1, 'event': 'request', 'method': 'POST', 'url': TARGET}) + '\n'
        + json.dumps({'id': 1, 'event': 'request_body', 'bytes': 100}) + '\n', encoding='utf-8')
    (tmp_path / 'corpos-privados.dpapi.jsonl').write_text(
        json.dumps({'id': 1, 'stage': 'request_body', 'dpapi': 'placeholder'}) + '\n', encoding='utf-8')
    with pytest.raises(ValueError):
        export(tmp_path, RULES, 'utf-8', decrypt=lambda _: 'dmw9MTA=')


def test_op380_keeps_full_action_and_only_attested_anonymous_months():
    rules = {'form': {'act': 'acao_op380', 'tot_dez': 'moeda_op380', 'seq_orcamento': 'inteiro'},
             'anonimos': 'moeda_op380'}
    action = b'SRENV|5701@' + b'@'.join([b'', b'1%2C00'] + [b''] * 10)
    cells = b'&=0%2C00&=1%2C00' + b'&=0%2C00' * 10
    raw = b'act=' + action + b'&tot_dez=%2C00' + cells + b'&seq_orcamento=1&dummy=123'
    result = sanitize(raw, 'application/x-www-form-urlencoded', 'iso-8859-1', rules)
    assert result['campos_omitidos'] == 1
    assert base64.b64decode(result['conteudo']['serializado_base64']) == raw.split(b'&dummy=')[0]

    conflicting = raw.replace(b'&=1%2C00', b'&=9%2C00')
    result = sanitize(conflicting, 'application/x-www-form-urlencoded', 'iso-8859-1', rules)
    assert result['campos_omitidos'] == 13
    assert all(param['nome'] for param in result['conteudo']['parametros'])

    bad_action = raw.replace(b'5701@', b'5701@credential@')
    result = sanitize(bad_action, 'application/x-www-form-urlencoded', 'iso-8859-1', rules)
    assert 'credential' not in json.dumps(result)
    assert {param['nome'] for param in result['conteudo']['parametros']} == {'tot_dez', 'seq_orcamento'}


def test_op380_projects_only_approved_grid_from_html():
    rules = {'html_xml_op380': True, 'xml': {'/rs/r/f0': 'inteiro', '/rs/r/f3': 'moeda_op380?'}}
    raw = (b'<script>session="private"</script><xml id="xmlsr"><rs><r>'
           b'<f0>5701</f0><f1>private-description</f1><f3>,00</f3></r></rs></xml>')
    result = sanitize(raw, 'text/html', 'iso-8859-1', rules)
    assert result['conteudo']['xml'] == '<rs><r><f0>5701</f0><f3>,00</f3></r></rs>'
    assert sanitize(raw + raw, 'text/html', 'iso-8859-1', rules)['estado'] == 'bloqueado'
