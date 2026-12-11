import sqlite3
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from pymysql.err import OperationalError

from modules.lg_pod.db_worker import DatabaseWorker
from modules.lg_pod.repository import Repository
from modules.lg_pod.service import execute
from modules.lg_pod import service
from datetime import date
from test_lg_pod import PERIOD, SETTINGS, Portal, pod


class InterfaceError(Exception): pass


class Server:
    def __init__(self, idle=1.0, clock=None):
        self.idle = idle
        self.clock = clock or time.monotonic
        self.advance_on_verify = None
        self.connections = []
        self.owner = None
        self.heartbeats = 0
        self.enough_heartbeats = threading.Event()
        self.verify_failed = threading.Event()
        self.release_error = False
        self.mutex = threading.Lock()
        self.fail_queries = {}
        self.run_active = True
        self.on_close = None
        self.verify_errors = 0
        self.other_runs = []
        self.items = {}
        self.item_rows = {}
        self.runs = {}
        self.checked_intents = threading.Event()

    def connect(self):
        conn = Connection(self, len(self.connections)+1)
        self.connections.append(conn)
        return conn


class Connection:
    def __init__(self, server, identifier):
        self.server, self.identifier = server, identifier
        self.thread = threading.get_ident()
        self.last_activity = server.clock()
        self.sql = []
        self.closed = False

    def cursor(self):
        assert threading.get_ident() == self.thread, 'Conexão compartilhada entre threads!'
        return Cursor(self)

    def close(self):
        assert threading.get_ident() == self.thread
        self.closed = True
        if self.server.owner == self.identifier:
            self.server.owner = None
        if self.server.on_close:
            self.server.on_close(self)


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.description, self.result, self.lastrowid = None, None, 0

    def __enter__(self): return self
    def __exit__(self, *args): pass

    def execute(self, sql, params):
        c, s = self.conn, self.conn.server
        c.sql.append(sql)
        if c.closed:
            raise InterfaceError(0, '')
        if 'IS_USED_LOCK' in sql and s.advance_on_verify is not None:
            s.advance_on_verify()
        current = s.clock()
        if current-c.last_activity > s.idle:
            c.closed = True
            raise OperationalError(2013, 'Lost connection to MySQL server during query')
        c.last_activity = current
        self.description = True
        if 'GET_LOCK(' in sql:
            ok = s.owner in (None, c.identifier)
            if ok: s.owner = c.identifier
            self.result = {'ok':int(ok)}
        elif '@@SESSION.wait_timeout' in sql:
            self.result = {'seconds':s.idle}
        elif 'IS_USED_LOCK' in sql:
            if s.verify_errors:
                s.verify_errors -= 1
                c.closed = True
                raise OperationalError(2013, 'Lost connection to MySQL server during query')
            ok = s.owner == c.identifier
            self.result = {'ok':int(ok)}
            if not ok: s.verify_failed.set()
            s.heartbeats += 1
            if s.heartbeats >= 15: s.enough_heartbeats.set()
        elif 'RELEASE_LOCK' in sql:
            if s.release_error:
                raise OperationalError(2013, 'release failed')
            s.owner = None
            self.result = {'ok':1}
        elif s.fail_queries.get(' '.join(sql.split()[:5]), 0):
            prefix = ' '.join(sql.split()[:5])
            s.fail_queries[prefix] -= 1
            c.closed = True
            raise OperationalError(2013, 'simulated sensitive parameter')
        elif 'LEFT JOIN lg_pod_execucoes other' in sql:
            self.result = (s.other_runs.copy() or [{'id': None}]) if s.run_active else []
        elif sql.startswith('SELECT * FROM lg_pod_itens WHERE execucao_id=%s AND pod_id=%s'):
            row = s.item_rows.get(tuple(params))
            self.result = dict(row) if row is not None else None
        elif sql.startswith('SELECT status,mensagem,finalizado_em FROM lg_pod_execucoes'):
            row = s.runs.get(params[0])
            self.result = dict(row) if row is not None else None
        elif sql.startswith('UPDATE lg_pod_execucoes SET status='):
            s.runs[params[3]] = dict(status=params[0], mensagem=params[1], finalizado_em=params[2])
            self.description = None
        elif sql.startswith('SELECT 1 AS ok FROM lg_pod_itens'):
            self.result = next(({'ok': 1} for (run_id, _), stage in s.items.items()
                                if run_id == params[0] and stage in ('MAPEAMENTO_SOLICITADO', 'ENVIO_SOLICITADO')
                                and (len(params) == 1 or _ != params[1])), None)
            s.checked_intents.set()
        elif sql.startswith('INSERT INTO lg_pod_itens'):
            fields = ('execucao_id', 'portal_user', 'transportador', 'pod_id', 'arquivo', 'nf',
                      'serie', 'chave_nota', 'status_portal', 'etapa', 'mensagem', 'atualizado_em')
            row = dict(zip(fields, params))
            key = (params[0], params[3])
            before = s.item_rows.get(key)
            row['id'] = before['id'] if before else len(s.item_rows) + 1
            if before:
                row['serie'] = row['serie'] or before['serie']
                row['chave_nota'] = row['chave_nota'] or before['chave_nota']
                row['arquivo'] = before['arquivo']
            s.item_rows[key] = row
            s.items[key] = row['etapa']
            self.description = None
            self.lastrowid = row['id']
        elif sql == 'BROKEN':
            c.closed = True
            raise OperationalError(2013, 'Lost connection to MySQL server during query')
        else:
            self.result = {'value':42}

    def fetchone(self): return self.result
    def fetchall(self): return self.result if isinstance(self.result, list) else [self.result]


class DatabaseLifecycleTests(unittest.TestCase):
    def test_history_read_reconnects_and_reacquires_before_replaying(self):
        for name in ('unresolved', 'previous'):
            with self.subTest(name=name):
                server = Server()
                server.fail_queries['SELECT i.* FROM lg_pod_itens i'] = 1
                with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
                    self.assertTrue(repo.lock())
                    repo.run_status('run', 'EXECUTANDO')
                    with self.assertLogs('modules.lg_pod.db_worker', level='WARNING') as logs:
                        args = ('user', 'ROBR_SC', 'run') if name == 'unresolved' else ('user', 'ROBR_SC', 'pod', 'run')
                        self.assertEqual(getattr(repo, name)(*args), [{'value': 42}] if name == 'unresolved' else {'value': 42})
                    self.assertIn(f'operacao={name}', logs.output[0])
                    self.assertNotIn('sensitive parameter', '\n'.join(logs.output))
                    self.assertEqual(server.owner, 2)
                    repo.assert_lock()
                    old, replacement = server.connections
                    self.assertTrue(old.closed)
                    self.assertEqual(old.thread, replacement.thread)
                    self.assertIn('GET_LOCK', replacement.sql[0])
                    self.assertIn('IS_USED_LOCK', replacement.sql[2])
                    self.assertIn("status='EXECUTANDO'", replacement.sql[3])
                    self.assertEqual(old.sql[-1], replacement.sql[5])
                self.assertIsNone(server.owner)

    def test_history_does_not_replay_if_account_lock_is_occupied(self):
        server = Server()
        server.fail_queries['SELECT i.* FROM lg_pod_itens i'] = 1
        def other_owner(connection):
            if connection.identifier == 1:
                server.owner = 999
        server.on_close = other_owner
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            with self.assertRaisesRegex(RuntimeError, 'readquirir o bloqueio'):
                repo.unresolved('user', 'ROBR_SC', 'run')
        self.assertEqual(len(server.connections), 2)
        self.assertEqual(len(server.connections[1].sql), 1)
        self.assertEqual(server.owner, 999)

    def test_history_does_not_replay_if_run_was_interrupted(self):
        server = Server()
        server.fail_queries['SELECT i.* FROM lg_pod_itens i'] = 1
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.run_active = False
            with self.assertRaisesRegex(RuntimeError, 'deixou de estar ativa'):
                repo.unresolved('user', 'ROBR_SC', 'run')
        self.assertEqual(len(server.connections), 2)
        self.assertFalse(any('SELECT i.*' in sql for sql in server.connections[1].sql))

    def test_persistent_2013_stops_after_one_replay(self):
        server = Server()
        server.fail_queries['SELECT i.* FROM lg_pod_itens i'] = 2
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            with self.assertRaises(OperationalError) as first:
                repo.unresolved('user', 'ROBR_SC', 'run')
            with self.assertRaises(OperationalError) as later:
                repo.assert_lock()
            self.assertIs(first.exception, later.exception)
        self.assertEqual(len(server.connections), 2)
        self.assertEqual(sum(sql.startswith('SELECT i.*') for conn in server.connections for sql in conn.sql), 2)

    def test_failed_final_status_with_2013_does_not_reconnect_or_repeat(self):
        server = Server()
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.fail_queries['UPDATE lg_pod_execucoes SET status=%s,mensagem=%s,finalizado_em=%s WHERE'] = 1
            with self.assertRaises(OperationalError):
                repo.run_status('run', 'CONCLUIDA', 'Finalizado', True)
        self.assertEqual(len(server.connections), 1)
        self.assertEqual(sum(sql.startswith('UPDATE') for sql in server.connections[0].sql), 2)

    def test_progress_reconciles_after_2013_without_repeating_portal_actions(self):
        server = Server()
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.fail_queries['UPDATE lg_pod_execucoes SET status=%s,mensagem=%s,finalizado_em=%s WHERE'] = 1
            repo.run_status('run', 'EXECUTANDO', 'Processando comprovante')
            repo.assert_lock()
            self.assertEqual(server.owner, 2)
            self.assertEqual(server.runs['run'], dict(status='EXECUTANDO',
                             mensagem='Processando comprovante', finalizado_em=None))
            replacement = server.connections[1].sql
            read = next(i for i, sql in enumerate(replacement) if sql.startswith('SELECT status,mensagem,'))
            write = next(i for i, sql in enumerate(replacement) if sql.startswith('UPDATE'))
            self.assertLess(read, write)
        self.assertEqual(len(server.connections), 2)
        self.assertEqual(sum(sql.startswith('UPDATE') for conn in server.connections for sql in conn.sql), 3)

    def test_keepalive_recovers_same_execution_and_preserves_completed_items(self):
        server = Server()
        server.other_runs = [{'id': 'old', 'status': 'INTERROMPIDA', 'finalizado_em': '2026-12-04'}]
        with Repository(connection_factory=server.connect, heartbeat_interval=0.02,
                        account=(SETTINGS.user, SETTINGS.carrier)) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            repo.item('run', SETTINGS, pod(), '000138810', 'ENVIADO')
            server.verify_errors = 1
            self.assertTrue(server.checked_intents.wait(2))
            repo.assert_lock()
            self.assertEqual(server.owner, 2)
            self.assertTrue(all(sql.startswith('SELECT') for sql in server.connections[1].sql))
            repo.run_status('run', 'EXECUTANDO', 'Continuando o mesmo lote')
        self.assertTrue(server.connections[0].closed)
        self.assertEqual(server.items, {('run', pod().pod_id): 'ENVIADO'})

    def test_assert_recovers_same_execution(self):
        server = Server()
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.verify_errors = 1
            repo.assert_lock()
            self.assertEqual(server.owner, 2)
            self.assertTrue(server.checked_intents.is_set())

    def test_assert_stops_when_lock_is_occupied(self):
        server = Server()

        def other_owner(connection):
            if connection.identifier == 1:
                server.owner = 999

        server.on_close = other_owner
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.verify_errors = 1
            with self.assertRaisesRegex(RuntimeError, 'readquirir o bloqueio'):
                repo.assert_lock()
        self.assertEqual(server.owner, 999)
        self.assertFalse(server.checked_intents.is_set())

    def test_assert_stops_when_another_run_finished_during_disconnect(self):
        server = Server()

        def other_run(connection):
            if connection.identifier == 1:
                server.other_runs.append({'id': 'other', 'status': 'CONCLUIDA', 'finalizado_em': '2026-12-04'})

        server.on_close = other_run
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.verify_errors = 1
            with self.assertRaisesRegex(RuntimeError, 'Outra execução'):
                repo.assert_lock()
        self.assertIsNone(server.owner)
        self.assertFalse(server.checked_intents.is_set())

    def test_assert_stops_after_one_failed_reconnection(self):
        server = Server()
        with Repository(connection_factory=server.connect, account=('user', 'ROBR_SC')) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            server.verify_errors = 2
            with self.assertRaises(OperationalError) as first:
                repo.assert_lock()
            with self.assertRaises(OperationalError) as later:
                repo.assert_lock()
            self.assertIs(first.exception, later.exception)
        self.assertEqual(len(server.connections), 2)
        self.assertEqual(server.verify_errors, 0)

    def test_assert_stops_before_http_when_intent_was_already_persisted(self):
        server = Server()
        with Repository(connection_factory=server.connect, account=(SETTINGS.user, SETTINGS.carrier)) as repo:
            self.assertTrue(repo.lock())
            repo.run_status('run', 'EXECUTANDO')
            repo.item('run', SETTINGS, pod(), '000138810', 'ENVIO_SOLICITADO')
            server.verify_errors = 1
            with self.assertRaisesRegex(RuntimeError, 'Mutação do portal pendente'):
                repo.assert_lock()
        self.assertEqual(server.items, {('run', pod().pod_id): 'ENVIO_SOLICITADO'})

    def test_keepalive_stops_without_repeating_http_when_mutation_is_in_flight(self):
        for method, stage in (('map', 'MAPEAMENTO_SOLICITADO'), ('approve', 'ENVIO_SOLICITADO')):
            with self.subTest(method=method):
                server = Server()
                portal = Portal()
                original = getattr(portal, method)

                def request(*args):
                    self.assertEqual(server.items[('run', portal.row.pod_id)], stage)
                    result = original(*args)
                    server.verify_errors = 1
                    self.assertTrue(server.checked_intents.wait(2))
                    return result

                server.items[('run', 'previously-sent')] = 'ENVIADO'
                with Repository(connection_factory=server.connect, heartbeat_interval=0.02,
                                account=(SETTINGS.user, SETTINGS.carrier)) as repo:
                    self.assertTrue(repo.lock())
                    repo.run_status('run', 'EXECUTANDO')
                    with mock.patch.object(portal, method, side_effect=request), \
                         mock.patch.object(repo, 'previous', return_value=None), \
                         mock.patch.object(repo, 'unresolved', return_value=[]):
                        with self.assertRaisesRegex(RuntimeError, 'Mutação do portal pendente'):
                            service.process(repo, portal, 'run', SETTINGS, *PERIOD, dry_run=False)
                self.assertEqual(portal.calls, ['search_nf', 'map'] + (['approve'] if method == 'approve' else []))
                self.assertEqual(server.items, {('run', portal.row.pod_id): stage, ('run', 'previously-sent'): 'ENVIADO'})
                self.assertTrue(all(sql.startswith('SELECT') for sql in server.connections[1].sql))

    def test_keepalive_survives_idle_period_without_sharing_connection(self):
        clock = [0.0]
        server = Server(idle=15.0, clock=lambda: clock[0])
        server.advance_on_verify = lambda: clock.__setitem__(0, clock[0]+2.0)
        with Repository(connection_factory=server.connect, heartbeat_interval=0.02) as repo:
            self.assertTrue(repo.lock())
            # Tempo de servidor simulado: 15 heartbeats x 2s = 30s, maior que o timeout de 15s.
            self.assertTrue(server.enough_heartbeats.wait(5))
            self.assertGreater(clock[0], server.idle)
            self.assertEqual(repo.query('SELECT value', one=True), {'value':42})
            repo.assert_lock()
        self.assertEqual(len(server.connections), 1)
        self.assertTrue(server.connections[0].closed)
        self.assertIsNone(server.owner)

    def test_second_execution_cannot_acquire_existing_lock(self):
        server = Server()
        with Repository(connection_factory=server.connect) as first:
            self.assertTrue(first.lock())
            with Repository(connection_factory=server.connect) as second:
                self.assertFalse(second.lock())
                with self.assertRaises(RuntimeError): second.assert_lock()
            first.assert_lock()

    def test_broken_query_is_never_replayed_or_reconnected(self):
        server = Server()
        with Repository(connection_factory=server.connect) as repo:
            self.assertTrue(repo.lock())
            with self.assertRaises(OperationalError) as original:
                repo.query('BROKEN')
            with self.assertRaises(OperationalError) as subsequent:
                repo.query('SELECT value')
            self.assertIs(original.exception, subsequent.exception)
        self.assertEqual(len(server.connections), 1)
        sql = server.connections[0].sql
        self.assertEqual(sql[-1], 'BROKEN')
        self.assertNotIn('SELECT RELEASE_LOCK(%s)', sql)

    def test_lost_lock_stops_worker_instead_of_reacquiring(self):
        server = Server()
        with Repository(connection_factory=server.connect, heartbeat_interval=0.02) as repo:
            repo.lock()
            server.owner = 999
            self.assertTrue(server.verify_failed.wait(2))
            with self.assertRaisesRegex(RuntimeError, 'Bloqueio MySQL perdido'):
                repo.assert_lock()
        self.assertEqual(sum('GET_LOCK(' in q for q in server.connections[0].sql), 1)

    def test_cleanup_error_never_masks_body_exception(self):
        server = Server()
        server.release_error = True
        with self.assertRaisesRegex(ValueError, 'erro original'):
            with Repository(connection_factory=server.connect) as repo:
                repo.lock()
                raise ValueError('erro original')
        self.assertTrue(server.connections[0].closed)

    def test_idle_timeout_without_activity_reproduces_2013(self):
        # Evidencia a diferença: cliente parado sem lock não ganha keepalive.
        server = Server(idle=0.01)
        with Repository(connection_factory=server.connect) as repo:
            server.connections[0].last_activity -= 1
            with self.assertRaises(OperationalError) as exc:
                repo.query('SELECT value')
        self.assertEqual(exc.exception.args[0], 2013)


class RecoveryRepo:
    def __init__(self, events, fail_status=False):
        self.events, self.fail_status = events, fail_status
        self.status = []
    def __enter__(self): self.events.append('enter'); return self
    def __exit__(self,*args): self.events.append('close')
    def lock(self): self.events.append('lock'); return True
    def interrupt_old(self,run): pass
    def assert_lock(self): self.events.append('assert_lock')
    def run_status(self,*args):
        self.status.append(args)
        if self.fail_status: raise InterfaceError(0,'')


class RecoveryPortal:
    def __init__(self,*args): pass
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def login(self): pass


class RecoveryTests(unittest.TestCase):
    def settings(self):
        return SimpleNamespace(user='test', carrier='ROBR_SC', operation='SC', password='dummy', validate=lambda **kwargs: None)

    def test_error_status_uses_fresh_connection_without_restarting_portal(self):
        events = []
        first, recovery = RecoveryRepo(events), RecoveryRepo(events)
        factory = mock.Mock(side_effect=[first, recovery])
        with mock.patch.object(service, 'process', side_effect=OperationalError(2013,'Lost connection')) as process:
            execute('run',self.settings(),date(2020,1,1),date(2020,1,2),True,
                    repo_factory=factory,portal_factory=RecoveryPortal)
        self.assertEqual(process.call_count,1)
        self.assertEqual(events, ['enter','lock','close','enter','close'])
        self.assertEqual(recovery.status[0][1],'ERRO')
        self.assertIn('2013', recovery.status[0][2])

    def test_error_reporting_failure_keeps_original_code_in_log(self):
        events = []
        first, recovery = RecoveryRepo(events), RecoveryRepo(events,fail_status=True)
        with mock.patch.object(service,'process',side_effect=OperationalError(2013,'Lost connection')), \
             mock.patch.object(service,'logger') as logger:
            execute('run',self.settings(),date(2020,1,1),date(2020,1,2),True,
                    repo_factory=mock.Mock(side_effect=[first,recovery]),portal_factory=RecoveryPortal)
        self.assertIn(2013,logger.error.call_args.args)
        self.assertIn(0,logger.error.call_args.args)


class HistoricalQueryTests(unittest.TestCase):
    def test_activity_includes_other_carrier_for_same_login_only(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('''CREATE TABLE lg_pod_execucoes(id TEXT, portal_user TEXT, transportador TEXT,
                        status TEXT, iniciado_em TEXT, finalizado_em TEXT)''')
        conn.executemany('INSERT INTO lg_pod_execucoes VALUES (?,?,?,?,?,?)', [
            ('current', 'user', 'ROBR_SC', 'EXECUTANDO', '2026-12-04 07:00:00', None),
            ('other-carrier', ' USER ', 'ROBR_PR', 'CONCLUIDA', '2026-12-04 06:55:00', '2026-12-04 07:10:00'),
            ('old', 'user', 'ROBR_SC', 'CONCLUIDA', '2026-12-04 06:00:00', '2026-12-04 06:30:00'),
            ('waiting', 'user', 'ROBR_SC', 'AGUARDANDO', '2026-12-04 07:05:00', None),
            ('blocked', 'user', 'ROBR_PR', 'BLOQUEADA', '2026-12-04 07:05:00', '2026-12-04 07:05:00'),
            ('another-account', 'another', 'ROBR_SC', 'EXECUTANDO', '2026-12-04 07:03:00', None),
        ])
        worker = DatabaseWorker.__new__(DatabaseWorker)
        worker.account = ('user', 'ROBR_SC')
        worker._sql = lambda conn, sql, params, **kwargs: conn.execute(sql.replace('%s', '?'), params).fetchall()
        self.assertEqual(worker._account_activity(conn, 'current'),
                         {('other-carrier', 'CONCLUIDA', '2026-12-04 07:10:00')})
        conn.execute("UPDATE lg_pod_execucoes SET status='INTERROMPIDA' WHERE id='current'")
        with self.assertRaisesRegex(RuntimeError, 'deixou de estar ativa'):
            worker._account_activity(conn, 'current')

    def test_latest_significant_real_event_per_pod(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.executescript('''CREATE TABLE lg_pod_execucoes(id TEXT,simulacao INT);
            CREATE TABLE lg_pod_itens(id INT,pod_id TEXT,execucao_id TEXT,portal_user TEXT,
                transportador TEXT,etapa TEXT);
            INSERT INTO lg_pod_execucoes VALUES ('real',0),('simulation',1),('current',0);''')
        rows = [(1,'A','real','MAPEADO'),(2,'A','simulation','ENVIADO'),
                (3,'B','real','MAPEADO'),(4,'B','real','ENVIADO'),
                (5,'C','real','CONFERIR'),(6,'C','real','IGNORADO'),
                (7,'D','real','CONFERIR'),(8,'D','current','ENVIADO'),
                (9,'E','real','CONFERIR'),(10,'E','real','LIBERADO')]
        for identifier,pod,run,stage in rows:
            conn.execute('INSERT INTO lg_pod_itens VALUES (?,?,?,?,?,?)',
                         (identifier,pod,run,'user','ROBR_SC',stage))
        repo = Repository.__new__(Repository)
        repo.account = ('user', 'ROBR_SC')
        repo.query = lambda sql,params,**kwargs: [dict(r) for r in conn.execute(sql.replace('%s','?'),params).fetchall()]
        result = repo.unresolved('user','ROBR_SC','current')
        self.assertEqual({row['id'] for row in result}, {1,5,7})
        conn.close()


if __name__ == '__main__': unittest.main()
