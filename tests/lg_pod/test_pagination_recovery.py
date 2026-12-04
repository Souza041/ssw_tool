"""Recomeçar somente consultas quando o portal altera a paginação."""
import unittest
from dataclasses import replace
import re
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET
import requests
from modules.lg_pod.portal import Portal, PortalError, PaginationChanged
from modules.lg_pod.presentation import overview
from modules.lg_pod.service import execute
import test_http_portal as http
from test_http_portal import ReplaySession, SETTINGS, PERIOD, response
from test_lg_pod import Repo


class PaginationRecoveryTests(unittest.TestCase):
    def hooks(self, session):
        helper = http.PaginationTests()
        helper.prepare(session, changed=True)
        changed = session.hook
        helper.prepare(session)
        stable = session.hook
        return changed, stable

    def portal(self, session):
        portal = Portal(SETTINGS, lambda: session)
        portal.__enter__()
        self.addCleanup(portal.__exit__)
        portal.login()
        return portal

    def test_search_discards_partial_pages_and_restarts(self):
        session = ReplaySession()
        changed, stable = self.hooks(session)
        calls = 0
        def hook(req):
            nonlocal calls
            action = parse_qs(urlsplit(req.url).query).get('action')
            if action == ['SYS_REFRESH']:
                calls += 1
                return (changed if calls == 1 else stable)(req)
            return stable(req)
        session.hook = hook
        portal = self.portal(session)
        rows = portal.search(*PERIOD)
        self.assertEqual([r.pod_id for r in rows], ['1717057', '9999999'])
        self.assertEqual(session.actions(), ['SearchLeft_button','SYS_REFRESH','SearchLeft_button','SYS_REFRESH'])
        self.assertIsNone(portal.mutation_attempted)
        self.assertEqual(len(portal.doc.pods), 2)

    def test_duplicate_disappears_after_read_retry(self):
        session = ReplaySession()
        _, stable = self.hooks(session)
        http.PaginationTests().prepare(session, duplicate=True)
        duplicate = session.hook

        def hook(req):
            if (parse_qs(urlsplit(req.url).query).get('action') == ['SYS_REFRESH']
                    and session.actions().count('SYS_REFRESH') == 1):
                return duplicate(req)
            return stable(req)

        session.hook = hook
        portal = self.portal(session)
        self.assertEqual([row.pod_id for row in portal.search(*PERIOD)], ['1717057', '9999999'])
        self.assertIsNone(portal.coverage_warning)
        self.assertEqual(session.actions().count('SYS_REFRESH'), 2)

    def test_equivalent_duplicate_at_same_form_path_has_one_selector(self):
        session = ReplaySession()
        http.PaginationTests().prepare(session, duplicate=True)
        duplicate = session.hook

        def hook(req):
            result = duplicate(req)
            if parse_qs(urlsplit(req.url).query).get('action') == ['SYS_REFRESH']:
                return response(req, result.text.replace('/pod_table_row/50', '/pod_table_row/3'))
            return result

        session.hook = hook
        portal = self.portal(session)
        self.assertEqual([row.pod_id for row in portal.search(*PERIOD)], ['1717057'])
        self.assertIn('Duplicatas equivalentes: 1', portal.coverage_warning)
        xml = ET.fromstring(portal.form.xml('Map', selected_left='1717057'))
        self.assertEqual(len(xml.findall('.//pod_table_row')), 1)

    def test_session_change_while_retrying_aborts_without_using_partial_rows(self):
        session = ReplaySession()
        changed, stable = self.hooks(session)

        def hook(req):
            action = parse_qs(urlsplit(req.url).query).get('action')
            if action == ['SearchLeft_button'] and session.actions().count('SearchLeft_button') == 2:
                return response(req, '<form>Login</form>')
            return (changed if action == ['SYS_REFRESH'] else stable)(req)

        session.hook = hook
        portal = self.portal(session)
        with self.assertRaisesRegex(PortalError, 'sessão expirada'):
            portal.search(*PERIOD)
        self.assertTrue(portal.failed)
        self.assertIsNone(portal.pagination_issue)
        self.assertEqual(session.actions(), ['SearchLeft_button', 'SYS_REFRESH', 'SearchLeft_button'])

    def test_missing_id_excluded_without_using_checkbox_as_identity(self):
        session = ReplaySession()
        _, stable = self.hooks(session)

        def hook(req):
            result = stable(req)
            if parse_qs(urlsplit(req.url).query).get('action') == ['SYS_REFRESH']:
                body, count = re.subn(r'<input name="ID_POD"[^>]+>', '', result.text)
                self.assertEqual(count, 1)
                return response(req, body)
            return result

        session.hook = hook
        portal = self.portal(session)
        self.assertEqual([row.pod_id for row in portal.search(*PERIOD)], ['1717057'])
        self.assertIn('Linhas sem ID válido: 1', portal.coverage_warning)
        self.assertEqual(portal.pagination_issue.pending_ids, ())
        with self.assertRaises(PaginationChanged):
            portal.refresh_pod('9999999')
        self.assertEqual(session.actions().count('SYS_REFRESH'), 6)
        self.assertNotIn('Map', session.actions())

    def test_constant_change_stops_after_three_read_attempts(self):
        session = ReplaySession()
        changed, stable = self.hooks(session)
        session.hook = changed
        portal = self.portal(session)
        with self.assertRaisesRegex(PaginationChanged, '2/3'):
            portal.search(*PERIOD)
        self.assertEqual(session.actions().count('SearchLeft_button'), 3)
        self.assertEqual(session.actions().count('SYS_REFRESH'), 3)
        self.assertNotIn('Map', session.actions())

    def mapping_ready(self, *, constant=False, wrong_invoice=False):
        session = ReplaySession()
        changed, stable = self.hooks(session)
        portal = self.portal(session)
        row = portal.search(*PERIOD)[0]
        invoice = portal.find_invoice('000138810')
        refresh_count = 0
        right_count = 0
        def hook(req):
            nonlocal refresh_count, right_count
            action = parse_qs(urlsplit(req.url).query).get('action')
            if action == ['SYS_REFRESH']:
                refresh_count += 1
                return (changed if constant or refresh_count == 1 else stable)(req)
            if action == ['SearchRight_button']:
                right_count += 1
                # Mesmo redesenho completo, agora com a lista da esquerda em 2 páginas.
                from types import SimpleNamespace
                fake_req = SimpleNamespace(url=req.url.replace('SearchRight_button', 'SearchLeft_button'))
                full = stable(fake_req).text
                if wrong_invoice:
                    full = full.replace('000138810|33|ROBR_SC|20261029', '000138810|44|ROBR_SC|20261029').replace('value="33"', 'value="44"')
                return response(req, full)
            return stable(req)
        session.hook = hook
        # Estado após SearchRight: primeira página apenas, duas linhas esperadas.
        portal.action('SearchLeft_button')
        session.calls.clear()
        return portal, session, row, invoice

    def test_map_requeries_then_sends_exactly_once(self):
        portal, session, row, invoice = self.mapping_ready()
        portal.map(row, invoice)
        actions = session.actions()
        self.assertEqual(actions.count('Map'), 1)
        self.assertEqual(actions[-4:], ['SearchLeft_button', 'SearchRight_button', 'SYS_REFRESH', 'Map'])
        self.assertIs(portal.mutation_attempted, True)
        self.assertNotIn('btnApprove', actions)
        xml = session.action_xml('Map')
        selected = xml.findall('.//SELECTED_KEY_LEFT[@Checked="true"]')
        self.assertEqual([v.get('Value') for v in selected], ['1717057'])

    def test_map_constant_change_never_sends(self):
        portal, session, row, invoice = self.mapping_ready(constant=True)
        with self.assertRaises(PaginationChanged):
            portal.map(row, invoice)
        self.assertIs(portal.mutation_attempted, False)
        self.assertEqual(session.actions().count('SYS_REFRESH'), 3)
        self.assertNotIn('Map', session.actions())

    def test_changed_invoice_identity_is_not_mapped(self):
        portal, session, row, invoice = self.mapping_ready(wrong_invoice=True)
        with self.assertRaises((PortalError, ValueError)):
            portal.map(row, invoice)
        self.assertIs(portal.mutation_attempted, False)
        self.assertNotIn('Map', session.actions())

    def test_network_failure_is_not_retried_as_list_change(self):
        session = ReplaySession()
        changed, stable = self.hooks(session)
        def hook(req):
            if parse_qs(urlsplit(req.url).query).get('action') == ['SYS_REFRESH']:
                raise requests.exceptions.ReadTimeout('test')
            return stable(req)
        session.hook = hook
        portal = Portal(replace(SETTINGS, read_attempts=1), lambda: session)
        portal.__enter__()
        self.addCleanup(portal.__exit__)
        portal.login()
        with self.assertRaises(PortalError): portal.search(*PERIOD)
        self.assertEqual(session.actions().count('SearchLeft_button'), 1)
        self.assertEqual(session.actions().count('SYS_REFRESH'), 1)

    def test_target_disappears_after_restart_no_map(self):
        portal, session, row, invoice = self.mapping_ready()
        initial_hook = session.hook
        def hook(req):
            result = initial_hook(req)
            action = parse_qs(urlsplit(req.url).query).get('action')
            if result is not None and action in [['SearchLeft_button'], ['SearchRight_button']]:
                return response(req, result.text.replace('1717057', '1234567'))
            return result
        session.hook = hook
        with self.assertRaisesRegex(PortalError, 'comprovante mudou'):
            portal.map(row, invoice)
        self.assertNotIn('Map', session.actions())
        self.assertIs(portal.mutation_attempted, False)

    def test_processing_continues_after_conflict_and_preserves_prior_writes(self):
        first, second, third = '1717057', '9999998', '9999999'
        row_pattern = re.compile(r'<table><tr path="/DATA/pod_table_list/pod_table_row/3">.*?</tr></table>', re.S)

        class RunRepo(Repo):
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def lock(self): return True
            def interrupt_old(self, run): pass
            def run_status(self, run, status, message, finished=False):
                self.final = (status, message, finished)

        def pod_row(pod_id, index, *, mapped=False, conflicting=False):
            row = row_pattern.search(http.fixture('mapped' if mapped else 'pending'))[0]
            row = row.replace('/pod_table_row/3', f'/pod_table_row/{index}').replace(first, pod_id)
            return row.replace('image-test', 'other-image') if conflicting else row

        for conflict_after in ('Map', 'btnApprove'):
            with self.subTest(conflict_after=conflict_after):
                session, repo = ReplaySession(), RunRepo()
                mutations = []
                mapped = set()
                conflict_id = first if conflict_after == 'Map' else second

                def hook(req):
                    action = parse_qs(urlsplit(req.url).query).get('action', [''])[0]
                    if action in {'SearchLeft_button', 'SearchRight_button'}:
                        rows = [pod_row(pod_id, index, mapped=pod_id in mapped)
                                for index, pod_id in enumerate((first, second, third), 3)]
                        if (conflict_after, first) in mutations:
                            rows.append(pod_row(conflict_id, 6, mapped=conflict_id in mapped, conflicting=True))
                        body = row_pattern.sub(''.join(rows), http.fixture('pending'), count=1)
                        body = body.replace('name="RECORD_COUNT" path="/DATA/pod_table_list" type="hidden" value="1"',
                                            f'name="RECORD_COUNT" path="/DATA/pod_table_list" type="hidden" value="{len(rows)}"')
                        return response(req, body)
                    if action in {'Map', 'btnApprove'}:
                        xml = ET.fromstring(req.body)
                        [selection] = xml.findall('.//SELECTED_KEY_LEFT[@Checked="true"]')
                        pod_id = selection.get('Value')
                        mutations.append((action, pod_id))
                        if action == 'Map':
                            mapped.add(pod_id)
                        return response(req, http.fixture('map_success' if action == 'Map' else 'approve_success'))

                session.hook = hook
                execute('run', SETTINGS, *PERIOD, False, repo_factory=lambda **kw: repo,
                        portal_factory=lambda settings: Portal(settings, lambda: session))
                valid = second if conflict_after == 'Map' else first
                expected = [('Map', valid), ('btnApprove', valid), ('Map', third), ('btnApprove', third)]
                if conflict_after == 'Map':
                    expected.insert(0, ('Map', first))
                self.assertEqual(mutations, expected)
                stages = {pod_id: stage for stage, pod_id, _ in repo.events}
                self.assertEqual(stages[conflict_id], 'MAPEADO' if conflict_after == 'Map' else 'ERRO_CONSULTA')
                self.assertEqual((stages[valid], stages[third]), ('ENVIADO', 'ENVIADO'))
                status, message, finished = repo.final
                self.assertEqual((status, finished), ('COM_PENDENCIAS', True))
                self.assertIn('Cobertura incompleta', message)
                view = overview({'run': {'status': status, 'mensagem': message}, 'counts': {'ENVIADO': 2}})
                self.assertIsNone(view['percent'])


if __name__ == '__main__': unittest.main()
