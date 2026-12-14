"""Offline regression: uncertain SQL acknowledgements and HTTP mutations."""
from datetime import date
from types import SimpleNamespace

import pytest
import requests
from pymysql.err import OperationalError

from modules.lg_pod import service
from modules.lg_pod.config import Settings
from modules.lg_pod.portal import Portal, PortalError, RecoverablePortalError, TransientReadError
from modules.lg_pod.repository import Repository


class FakeDatabase:
    def __init__(self):
        self.owner = None
        self.rows = {}
        self.activity = []
        self.runs = {}
        self.fail_stage = None
        self.mode = None
        self.attempts = []
        self.connections = 0
        self.fail_verify = False
        self.fail_snapshot = False
        self.fail_progress = None
        self.progress_attempts = []

    def connect(self):
        self.connections += 1
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.open = True

    def close(self):
        self.open = False
        if self.db.owner is self:
            self.db.owner = None

    def cursor(self):
        return FakeCursor(self)


class FakeCursor:
    fields = ('execucao_id', 'portal_user', 'transportador', 'pod_id', 'arquivo', 'nf',
              'serie', 'chave_nota', 'status_portal', 'etapa', 'mensagem', 'atualizado_em')

    def __init__(self, conn):
        self.conn, self.db = conn, conn.db
        self.description = True
        self.result = None
        self.lastrowid = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result

    def execute(self, sql, params):
        db = self.db
        sql = ' '.join(sql.split())
        if sql.startswith('SELECT GET_LOCK'):
            ok = db.owner is None or db.owner is self.conn
            if ok:
                db.owner = self.conn
            self.result = {'ok': int(ok)}
        elif sql.startswith('SELECT @@SESSION.wait_timeout'):
            self.result = {'seconds': 600}
        elif sql.startswith('SELECT IS_USED_LOCK'):
            if db.fail_verify:
                db.fail_verify = False
                self.conn.close()
                raise OperationalError(2013, 'simulated loss')
            self.result = {'ok': int(db.owner is self.conn)}
        elif sql.startswith('SELECT RELEASE_LOCK'):
            if db.owner is self.conn:
                db.owner = None
            self.result = {'ok': 1}
        elif sql.startswith('SELECT other.id'):
            run = db.runs.get(params[0])
            self.result = (db.activity or [{'id': None, 'status': None, 'finalizado_em': None}]) if run and run['status'] == 'EXECUTANDO' else []
        elif sql.startswith('SELECT * FROM lg_pod_itens WHERE execucao_id=%s AND pod_id=%s'):
            if db.fail_snapshot:
                db.fail_snapshot = False
                self.conn.close()
                raise OperationalError(2013, 'simulated snapshot loss')
            row = db.rows.get(tuple(params))
            self.result = dict(row) if row else None
        elif sql.startswith('SELECT 1 AS ok FROM lg_pod_itens'):
            self.result = next(({'ok': 1} for (rid, pid), row in db.rows.items()
                                if rid == params[0] and (len(params) == 1 or pid != params[1])
                                and row['etapa'] in {'MAPEAMENTO_SOLICITADO', 'ENVIO_SOLICITADO'}), None)
        elif sql.startswith('SELECT status,mensagem,finalizado_em FROM lg_pod_execucoes'):
            self.result = db.runs.get(params[0])
        elif sql.startswith('UPDATE lg_pod_execucoes SET status='):
            self.description = None
            updated = dict(status=params[0], mensagem=params[1], finalizado_em=params[2])
            db.progress_attempts.append(params[1])
            if db.fail_progress and params[1] == 'new progress':
                mode, db.fail_progress = db.fail_progress, None
                if mode == 'committed':
                    db.runs[params[3]] = updated
                self.conn.close()
                raise OperationalError(2013, 'simulated loss')
            db.runs[params[3]] = updated
        elif sql.startswith('INSERT INTO lg_pod_itens'):
            self.description = None
            row = dict(zip(self.fields, params))
            key = (row['execucao_id'], row['pod_id'])
            before = db.rows.get(key)
            row['id'] = before['id'] if before else len(db.rows) + 1
            if before:
                row['serie'] = row['serie'] or before['serie']
                row['chave_nota'] = row['chave_nota'] or before['chave_nota']
                row['arquivo'] = before['arquivo']
            db.attempts.append(row['etapa'])
            self.lastrowid = row['id']
            if row['etapa'] == db.fail_stage:
                db.fail_stage = None
                if db.mode == 'committed':
                    db.rows[key] = row
                elif db.mode == 'diverged':
                    db.rows[key] = {**row, 'mensagem': 'unexpected'}
                elif db.mode == 'other_run':
                    db.activity = [{'id': 'other', 'status': 'EXECUTANDO', 'finalizado_em': None}]
                elif db.mode == 'other_intent':
                    db.rows[(key[0], 'other')] = {**row, 'pod_id': 'other', 'etapa': 'ENVIO_SOLICITADO'}
                self.conn.close()
                raise OperationalError(2013, 'simulated loss')
            db.rows[key] = row
        else:
            raise AssertionError(sql)


@pytest.fixture
def repo_fixture():
    db = FakeDatabase()
    settings = SimpleNamespace(user='test', carrier='ROBR_SP')
    row = SimpleNamespace(pod_id='42', filename='test.jpg', status='PENDING')
    invoice = SimpleNamespace(values={'LD_NF_SERIE': '1', 'KEY_CODE': 'key'})
    with Repository(connection_factory=db.connect, account=(settings.user, settings.carrier)) as repo:
        assert repo.lock()
        repo.run_status('run', 'EXECUTANDO', 'start')
        yield db, repo, settings, row, invoice


@pytest.mark.parametrize('mode,expected', [('committed', 1), ('not_committed', 2)])
def test_item_insert_reconciles_before_replaying(repo_fixture, mode, expected):
    db, repo, settings, row, invoice = repo_fixture
    db.fail_stage, db.mode = 'CONSULTANDO', mode
    repo.item('run', settings, row, '123', 'CONSULTANDO', 'test')
    assert db.rows[('run', '42')]['etapa'] == 'CONSULTANDO'
    assert db.attempts.count('CONSULTANDO') == expected
    assert db.connections == 2
    repo.assert_lock()


@pytest.mark.parametrize('stage,next_stage', [('MAPEAMENTO_SOLICITADO', 'MAPEADO'), ('ENVIO_SOLICITADO', 'ENVIADO')])
@pytest.mark.parametrize('mode,expected', [('committed', 1), ('not_committed', 2)])
def test_confirmed_mutation_journal_reconciles_only_own_intent(repo_fixture, stage, next_stage, mode, expected):
    db, repo, settings, row, invoice = repo_fixture
    repo.item('run', settings, row, '123', stage, 'intent', invoice)
    db.fail_stage, db.mode = next_stage, mode
    repo.item('run', settings, row, '123', next_stage, 'confirmed', invoice)
    assert db.rows[('run', '42')]['etapa'] == next_stage
    assert db.attempts.count(next_stage) == expected


@pytest.mark.parametrize('mode', ['diverged', 'other_run', 'other_intent'])
def test_reconciliation_refuses_changed_state(repo_fixture, mode):
    db, repo, settings, row, invoice = repo_fixture
    db.fail_stage, db.mode = 'CONSULTANDO', mode
    with pytest.raises(RuntimeError):
        repo.item('run', settings, row, '123', 'CONSULTANDO', 'test')
    assert db.attempts.count('CONSULTANDO') == 1


def test_assert_lock_remains_fail_closed_with_pending_intent(repo_fixture):
    db, repo, settings, row, invoice = repo_fixture
    repo.item('run', settings, row, '123', 'ENVIO_SOLICITADO', 'intent', invoice)
    db.fail_verify = True
    with pytest.raises(RuntimeError, match='Mutação do portal pendente'):
        repo.assert_lock()
    assert db.rows[('run', '42')]['etapa'] == 'ENVIO_SOLICITADO'
    repo.item('run', settings, row, '123', 'MAPEADO', 'not sent', invoice)
    repo.assert_lock()
    assert db.rows[('run', '42')]['etapa'] == 'MAPEADO'


def test_pending_intent_cannot_be_overwritten_by_unrelated_stage(repo_fixture):
    db, repo, settings, row, invoice = repo_fixture
    repo.item('run', settings, row, '123', 'ENVIO_SOLICITADO', 'intent', invoice)
    with pytest.raises(RuntimeError, match='Transição'):
        repo.item('run', settings, row, '123', 'CONSULTANDO', 'test')
    assert db.rows[('run', '42')]['etapa'] == 'ENVIO_SOLICITADO'


class BatchRepository:
    def __init__(self):
        self.items = []
    def unresolved(self, *args): return []
    def previous(self, *args): return None
    def assert_lock(self): pass
    def item(self, run, settings, row, nf, stage, *args):
        self.items.append((row.pod_id, stage))


class BatchPortal:
    def __init__(self, failure):
        self.failure = failure
        self.rows = {pid: SimpleNamespace(pod_id=pid, filename=f'{pid}.jpg', status='PENDING', values={})
                     for pid in ('1', '2')}
        self.pagination_issue = self.coverage_warning = None
        self.calls = []
        self.mutation_attempted = None
        self.recoveries = 0
    def search(self, *_): return list(self.rows.values())
    def refresh_pod(self, pid): return self.rows[pid]
    def find_invoice(self, nf):
        return SimpleNamespace(nf=nf, values={'LD_NF_SERIE': '1', 'KEY_CODE': 'key'})
    def map(self, pod, invoice):
        self.mutation_attempted = True
        self.calls.append(('map', pod.pod_id))
        if self.failure == 'map' and pod.pod_id == '1':
            raise RecoverablePortalError('network')
        self.rows[pod.pod_id] = SimpleNamespace(pod_id=pod.pod_id, filename=pod.filename, status='MAPPED',
              values={'POD_STATUS': '2', 'P_CARR_CD': 'ROBR_SP', 'NOTAS_MAPEADAS': pod.pod_id})
        return 'mapped'
    def approve(self, pod):
        self.mutation_attempted = True
        self.calls.append(('approve', pod.pod_id))
        if pod.pod_id == '1':
            if self.failure == 'approve':
                raise RecoverablePortalError('network')
            if self.failure == 'tls':
                raise PortalError('certificate')
        return 'sent'
    def reconnect(self):
        self.recoveries += 1


@pytest.mark.parametrize('operation', ['map', 'approve'])
def test_uncertain_http_item_isolated_and_next_pod_processed(monkeypatch, operation):
    monkeypatch.setattr(service, 'eligibility', lambda row, carrier: (row.pod_id, ''))
    portal, repo = BatchPortal(operation), BatchRepository()
    settings = SimpleNamespace(user='test', carrier='ROBR_SP')
    assert service.process(repo, portal, 'run', settings, date(2026, 12, 8), date(2026, 12, 8), False)
    assert ('1', 'CONFERIR') in repo.items
    assert ('2', 'ENVIADO') in repo.items
    assert portal.calls.count((operation, '1')) == 1
    if operation == 'map':
        assert ('approve', '1') not in portal.calls
    assert portal.recoveries == 1


def test_nonrecoverable_portal_failure_stops_batch(monkeypatch):
    monkeypatch.setattr(service, 'eligibility', lambda row, carrier: (row.pod_id, ''))
    portal, repo = BatchPortal('tls'), BatchRepository()
    settings = SimpleNamespace(user='test', carrier='ROBR_SP')
    with pytest.raises(RuntimeError):
        service.process(repo, portal, 'run', settings, date(2026, 12, 8), date(2026, 12, 8), False)
    assert ('1', 'CONFERIR') in repo.items
    assert ('map', '2') not in portal.calls
    assert portal.recoveries == 0


def test_journal_failure_never_reconnects_or_continues(monkeypatch):
    monkeypatch.setattr(service, 'eligibility', lambda row, carrier: (row.pod_id, ''))
    portal, repo = BatchPortal('approve'), BatchRepository()
    original_item = repo.item
    def item(run, settings, row, nf, stage, *args):
        if stage == 'CONFERIR':
            raise RuntimeError('database failed')
        original_item(run, settings, row, nf, stage, *args)
    repo.item = item
    with pytest.raises(RuntimeError, match='Não foi possível atualizar'):
        service.process(repo, portal, 'run', SimpleNamespace(user='test', carrier='ROBR_SP'),
                        date(2026, 12, 8), date(2026, 12, 8), False)
    assert portal.recoveries == 0
    assert ('map', '2') not in portal.calls


def test_fresh_session_budget_and_no_cookie_reuse(monkeypatch):
    settings = Settings('test', 'test', 'ROBR_SP', date(2025, 1, 1))
    sessions, delays, logins = [], [], []
    def new_session():
        session = requests.Session()
        sessions.append(session)
        return session
    with Portal(settings, session_factory=new_session, sleep_fn=delays.append) as portal:
        monkeypatch.setattr(portal, 'login', lambda: logins.append(portal.session))
        portal.session.cookies.set('old', 'secret')
        for _ in range(3):
            portal.reconnect()
            assert not portal.session.cookies
        with pytest.raises(PortalError, match='Limite'):
            portal.reconnect()
    assert len(sessions) == 4 and len(logins) == 3
    assert delays == [15, 30, 45]


@pytest.mark.parametrize('recoverable', [True, False])
def test_mutation_transport_never_retries_post(monkeypatch, recoverable):
    settings = Settings('test', 'test', 'ROBR_SP', date(2025, 1, 1))
    portal = Portal(settings, sleep_fn=lambda _: None)
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise TransientReadError('simulated', reconnectable=recoverable)
    monkeypatch.setattr(portal, '_http_once', fail)
    expected = RecoverablePortalError if recoverable else PortalError
    with pytest.raises(expected) as exc:
        portal._http('POST', 'https://tms.br.lge.com/base/view.x2ps?action=btnApprove', label='btnApprove')
    assert len(calls) == 1
    if not recoverable:
        assert not isinstance(exc.value, RecoverablePortalError)


def test_lock_rechecked_immediately_before_http_mutation(monkeypatch):
    settings = Settings('test', 'test', 'ROBR_SP', date(2025, 1, 1))
    with Portal(settings) as portal:
        portal.mutation_attempted = False
        def no_lock():
            raise RuntimeError('lock lost')
        portal.before_mutation = no_lock
        def forbidden(*args, **kwargs):
            pytest.fail('HTTP must not be called without the lock')
        monkeypatch.setattr(portal.session, 'request', forbidden)
        with pytest.raises(RuntimeError, match='lock lost'):
            portal._http_once('POST', settings.base_url + '/base/view.x2ps?action=Map', label='Map')
        assert portal.mutation_attempted is False


@pytest.mark.parametrize('mode,expected', [('committed', 1), ('not_committed', 2)])
def test_progress_update_reconciles_before_replaying(repo_fixture, mode, expected):
    db, repo, *_ = repo_fixture
    db.fail_progress = mode
    repo.run_status('run', 'EXECUTANDO', 'new progress')
    assert db.runs['run']['mensagem'] == 'new progress'
    assert db.progress_attempts.count('new progress') == expected


def test_read_recovers_once_and_never_retries_nonrecoverable():
    repo, portal = BatchRepository(), BatchPortal(None)
    calls = []
    def read():
        calls.append(1)
        if len(calls) == 1:
            raise RecoverablePortalError('network')
        return 'ok'
    assert service.read_with_reconnect(repo, portal, read) == 'ok'
    assert len(calls) == 2 and portal.recoveries == 1
    def denied():
        raise PortalError('auth rejected')
    with pytest.raises(PortalError):
        service.read_with_reconnect(repo, portal, denied)
    assert portal.recoveries == 1


def test_recovery_failure_stops_without_repeating_mutation(monkeypatch):
    monkeypatch.setattr(service, 'eligibility', lambda row, carrier: (row.pod_id, ''))
    portal, repo = BatchPortal('approve'), BatchRepository()
    def failed_reconnect():
        raise RecoverablePortalError('still unavailable')
    portal.reconnect = failed_reconnect
    with pytest.raises(RecoverablePortalError):
        service.process(repo, portal, 'run', SimpleNamespace(user='test', carrier='ROBR_SP'),
                        date(2026, 12, 8), date(2026, 12, 8), False)
    assert ('1', 'CONFERIR') in repo.items
    assert portal.calls.count(('approve', '1')) == 1
    assert ('map', '2') not in portal.calls


def test_snapshot_recovery_with_own_pending_intent(repo_fixture):
    db, repo, settings, row, invoice = repo_fixture
    repo.item('run', settings, row, '123', 'ENVIO_SOLICITADO', 'intent', invoice)
    db.fail_snapshot = True
    repo.item('run', settings, row, '123', 'ENVIADO', 'confirmed', invoice)
    repo.assert_lock()
    assert db.rows[('run', '42')]['etapa'] == 'ENVIADO'
    assert db.connections == 2


@pytest.mark.parametrize('intent,stage,action', [
    ('MAPEAMENTO_SOLICITADO', 'ERRO_CONSULTA', 'map'),
    ('ENVIO_SOLICITADO', 'MAPEADO', 'approve'),
])
def test_pre_dispatch_lock_recovery_never_calls_http(monkeypatch, intent, stage, action):
    from modules.lg_pod.db_worker import MutationRecoveryRequired
    monkeypatch.setattr(service, 'eligibility', lambda row, carrier: (row.pod_id, ''))
    portal, repo = BatchPortal(None), BatchRepository()
    blocked = []
    def check():
        if repo.items and repo.items[-1] == ('1', intent) and not blocked:
            blocked.append(True)
            raise MutationRecoveryRequired('pending')
    repo.assert_lock = check
    assert service.process(repo, portal, 'run', SimpleNamespace(user='test', carrier='ROBR_SP'),
                           date(2026, 12, 8), date(2026, 12, 8), False)
    assert blocked and ('1', stage) in repo.items
    assert (action, '1') not in portal.calls
    assert ('2', 'ENVIADO') in repo.items
