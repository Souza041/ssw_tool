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


@pytest.mark.parametrize("profile", ["SC", "PR", "SP"])
def test_comparative_metrics_keep_read_retry_and_never_retry_mutation(profile, caplog):
    from modules.lg_pod.config import Settings
    from modules.lg_pod.portal import RecoverablePortalError, TransientReadError

    settings = Settings("private-user", "private-password", f"ROBR_{profile}", START,
                        operation=profile, read_attempts=2)
    portal = Portal(settings, sleep_fn=lambda _: None)
    portal.run_metrics = ("run", START, END, "envio")
    portal._http_once = Mock(side_effect=[
        TransientReadError("private-response"), "ok",
        TransientReadError("private-response", reconnectable=True),
    ])
    url = settings.base_url + "/base/view.x2ps?action="
    assert portal._http("POST", url + "SYS_REFRESH", label="SYS_REFRESH") == "ok"
    with pytest.raises(RecoverablePortalError):
        portal._http("POST", url + "Map", label="Map")
    portal.log_performance()
    assert portal._http_once.call_count == 3
    assert f"LG POD PERF [{profile}] run=run modo=envio" in caplog.text
    assert "acao=SYS_REFRESH chamadas=2 erros=1 retries=1" in caplog.text
    assert "acao=Map chamadas=1 erros=1 retries=0" in caplog.text
    diagnostic_lines = [line for line in caplog.text.splitlines() if "LG POD PERF" in line]
    assert len(diagnostic_lines) == 3
    assert all("private-" not in line for line in diagnostic_lines)


@pytest.mark.parametrize("profile", ["SC", "PR", "SP"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_progress_counts_query_and_historical_pods_once(profile, interrupt):
    from collections import Counter
    from modules.lg_pod.portal import RecoverablePortalError
    from modules.lg_pod.presentation import overview

    carrier = f"ROBR_{profile}"
    settings = SimpleNamespace(user="test", carrier=carrier, operation=profile)

    def make_pod(pid, mapped=False):
        original = pod(str(pid), mapped=mapped)
        return Row("pod", {**original.values, "P_CARR_CD": carrier,
                           "IMAGE_NAME": f"{carrier}_000{pid}.png"}, original.path)

    states, readings, maps, approvals = {}, [], [], []
    rows = [make_pod(i) for i in range(1, 32)]
    history = [{"pod_id": str(i), "arquivo": "", "nf": "", "serie": "", "chave_nota": "",
                "etapa": "CONFERIR" if i <= 49 else "MAPEADO"} for i in range(32, 53)]
    repo = SimpleNamespace(unresolved=lambda *args: history + history[:1],
                           previous=lambda *args: None, assert_lock=lambda: None,
                           item=lambda run, settings, row, nf, stage, *args: states.update({row.pod_id: stage}))

    class SimulatedPortal(Portal):
        def search(self, start, end):
            self.start, self.end = start, end
            return rows

        def reconnect(self):
            self.session_recoveries += 1
            self.search(self.start, self.end)

        def find_invoice(self, nf):
            if interrupt and nf == "0008":
                raise RuntimeError("interrupção simulada")
            if nf == "0001" and not self.session_recoveries:
                raise RecoverablePortalError("simulated")
            return Row("invoice", {"LD_NF_NO": nf, "KEY_CODE": nf})

        def map(self, current, invoice):
            maps.append(current.pod_id)
            return "SUCCESS"

        def refresh_pod(self, pid):
            # After Map the left list is rebuilt around the updated POD.
            return make_pod(pid, mapped=True)

        def approve(self, current):
            approvals.append(current.pod_id)
            return "SUCCESS"

    def progress(message):
        readings.append(overview({"run": {"status": "EXECUTANDO", "mensagem": message},
                                  "counts": Counter(states.values())}))

    portal = SimulatedPortal(settings)
    if interrupt:
        with pytest.raises(RuntimeError, match="interrupção simulada"):
            process(repo, portal, "run", settings, START, END, False, progress)
        assert readings[-1]["done"] == 7
        assert readings[-1]["percent"] == 22
        assert maps == approvals == [str(i) for i in range(1, 8)]
        return
    assert process(repo, portal, "run", settings, START, END, False, progress)
    assert portal.session_recoveries == 1
    assert maps == approvals == [str(i) for i in range(1, 32)]
    assert Counter(states.values()) == {"ENVIADO": 31, "CONFERIR": 18, "MAPEADO": 3}
    assert all(view["total"] == 31 and view["done"] <= 31 for view in readings[1:])
    assert (readings[-1]["done"], readings[-1]["historical"], readings[-1]["percent"]) == (31, 21, 100)


def test_old_progress_with_historical_items_has_no_false_percentage():
    from modules.lg_pod.presentation import overview

    view = overview({"run": {"status": "EXECUTANDO", "mensagem": "Consultando NF 1 — comprovante 20/31."},
                     "counts": {"ENVIADO": 19, "MAPEADO": 14, "CONFERIR": 18, "ENVIO_SOLICITADO": 1}})
    assert view["done"] is None
    assert view["percent"] is None
    assert view["total"] is None


@pytest.mark.parametrize("profile", ["SC", "PR", "SP"])
def test_module_open_retries_only_the_workflow_get(profile):
    from modules.lg_pod.config import Settings
    from modules.lg_pod.portal import TransientReadError

    settings = Settings("test", "pw", f"ROBR_{profile}", START, operation=profile, read_attempts=2)
    portal = Portal(settings, sleep_fn=lambda _: None)
    portal.workflow_url = settings.base_url + "/base/start.x2ps?START_WORKFLOW=tiWPodMap"
    portal._http_once = Mock(side_effect=[TransientReadError("timeout"), "ok"])
    assert portal._http("GET", portal.workflow_url, label="abertura do mapeamento") == "ok"
    assert portal._http_once.call_count == 2
    assert portal.http_metrics["abertura do mapeamento"]["retries"] == 1
