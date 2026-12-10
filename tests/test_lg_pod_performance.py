from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from modules.lg_pod.parser import Row
from modules.lg_pod.portal import Portal, PaginationChanged
from modules.lg_pod.service import process

START, END = date(2026, 11, 1), date(2026, 11, 30)
SETTINGS = SimpleNamespace(user='test', carrier='ROBR_SC', operation='SC', password='', proxy_password='')


def pod(pid='1', day='06/11/2026', mapped=False):
    return Row('pod', {'ID_POD': pid, 'IMAGE_NAME': f'ROBR_SC_000{pid}.png',
                       'POD_CREATION_DATE': day, 'P_CARR_CD': 'ROBR_SC',
                       'STATUS': 'MAPPED' if mapped else 'PENDING',
                       'POD_STATUS': '2' if mapped else '0',
                       'NOTAS_MAPEADAS': f'000{pid}' if mapped else ''},
               f'/DATA/pod_table_list/pod_table_row/{pid}')


@pytest.mark.parametrize('raw,expected', [
    ('06/11/2026', (date(2026, 11, 6),)*2),
    ('', (START, END)), ('31/11/2026', (START, END)),
    ('01/12/2026', (START, END)), ('2026-11-06', (START, END)),
])
def test_period_uses_only_creation_date_within_requested_range(raw, expected):
    assert Portal.pod_search_period(pod(day=raw), START, END) == expected


def test_prepare_reuses_day_and_retries_incomplete_scope():
    portal = Portal(SETTINGS)
    calls = []
    def search(start, end):
        calls.append((start, end))
        portal.start, portal.end = start, end
        portal.pagination_issue = None
    portal.search = search
    portal.prepare_pod_search(pod(), START, END)
    portal.prepare_pod_search(pod('2'), START, END)
    assert len(calls) == 1
    portal.pagination_issue = PaginationChanged('partial')
    portal.prepare_pod_search(pod('2'), START, END)
    portal.prepare_pod_search(pod('3', '07/11/2026'), START, END)
    assert len(calls) == 3
    assert calls[-1] == (date(2026, 11, 7),)*2


def test_process_does_not_refresh_before_nf_and_preserves_mutation_order():
    rows = [pod('1'), pod('2', '07/11/2026'), pod('3')]
    events = []
    class FakePortal(Portal):
        def search(self, start, end):
            self.start, self.end = start, end
            self.pagination_issue = None
            events.append(('search', start, end))
            return rows
        def find_invoice(self, nf):
            events.append(('nf', nf))
            if nf == '0003':
                raise ValueError('NF não encontrada.')
            return Row('invoice', {'LD_NF_NO': nf, 'LD_NF_SERIE': '3', 'KEY_CODE': nf+'|3|ROBR_SC|1'})
        def map(self, current, invoice):
            events.append(('map', current.pod_id))
            return 'SUCCESS'
        def refresh_pod(self, pid):
            events.append(('refresh', pid, self.start, self.end))
            return pod(pid, next(r.values['POD_CREATION_DATE'] for r in rows if r.pod_id == pid), mapped=True)
        def approve(self, current):
            events.append(('approve', current.pod_id))
            return 'sucesso'
    repo = SimpleNamespace(unresolved=lambda *args: [], previous=lambda *args: None,
                           item=lambda run, settings, row, nf, stage, *args: events.append(('journal', row.pod_id, stage)),
                           assert_lock=lambda: events.append(('lock',)))
    assert process(repo, FakePortal(SETTINGS), 'run', SETTINGS, START, END, False)
    assert [e[1] for e in events if e[0] == 'nf'] == ['0001','0003','0002']
    assert [e[1] for e in events if e[0] == 'refresh'] == ['1','2']
    assert len([e for e in events if e[0] == 'search']) == 3
    for pid in ('1','2'):
        assert events.index(('journal',pid,'MAPEAMENTO_SOLICITADO')) < events.index(('map',pid))
        assert events.index(('journal',pid,'ENVIO_SOLICITADO')) < events.index(('approve',pid))
        assert events.index(('approve',pid)) < events.index(('journal',pid,'ENVIADO'))
    assert ('journal','3','ERRO_CONSULTA') in events
    assert ('map','3') not in events


def test_map_missing_pod_never_posts():
    portal = Portal(SETTINGS)
    portal.load_pods = lambda: []
    portal.action = Mock()
    with pytest.raises(PaginationChanged):
        portal.map(pod(), Row('invoice', {'LD_NF_NO':'0001'}))
    assert portal.mutation_attempted is False
    portal.action.assert_not_called()


def test_http_metrics_count_success_and_failure_without_changing_result():
    portal = Portal(SETTINGS)
    portal._http_once = Mock(side_effect=['ok', RuntimeError('test')])
    assert portal._timed_http_once('POST','unused', label='Map') == 'ok'
    with pytest.raises(RuntimeError):
        portal._timed_http_once('POST','unused', label='Map')
    assert portal.http_metrics['Map']['calls'] == 2
    assert portal.http_metrics['Map']['errors'] == 1
    assert portal.http_metrics['Map']['seconds'] >= 0
