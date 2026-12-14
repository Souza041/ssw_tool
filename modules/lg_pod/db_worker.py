"""Serializa consultas e keepalive na conexão que possui o lock da conta."""
from concurrent.futures import Future, TimeoutError as FutureTimeout
import logging
import os
import re
import queue
import threading
import time
from pymysql.err import OperationalError

logger = logging.getLogger(__name__)


def error_code(exc):
    args = getattr(exc, 'args', ())
    return args[0] if args and isinstance(args[0], int) else None


def safe_error_message(exc):
    message = str(exc)
    for name in tuple(os.environ):
        if not (name.startswith('LG_POD_') and name.endswith('PASSWORD')):
            continue
        secret = os.getenv(name, '')
        if secret:
            message = message.replace(secret, '[redigido]')
    message = re.sub(r'https?://[^\s]+', '[URL]', message)
    return message.replace('\n', ' ')[:400]


class MutationRecoveryRequired(RuntimeError):
    """Lock recuperado, mas nenhuma mutação pode começar antes da reconciliação."""


class DatabaseWorker:
    def __init__(self, factory, lock_name, interval=5.0, timeout=150.0, *, account=None):
        if interval <= 0 or timeout <= 0:
            raise ValueError('Intervalos do banco devem ser positivos.')
        self.factory, self.lock_name = factory, lock_name
        self.account = account
        self.interval, self.timeout = interval, timeout
        self.submission_lock = threading.Lock()
        self.jobs = queue.Queue()
        self.ready = Future()
        self.failure = None
        self.last_success = None
        self.sql_metrics = {}
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name='lg-pod-mysql', daemon=True)
        self.thread.start()
        try:
            self.ready.result(timeout=self.timeout)
        except BaseException:
            self.close()
            raise

    def _sql(self, conn, sql, params=(), one=False, *, operation=None):
        started = time.monotonic()
        idle = 0.0 if self.last_success is None else started-self.last_success
        label = operation or ' '.join(sql.split()[:5])
        metric = self.sql_metrics.setdefault(label, {'calls': 0, 'seconds': 0.0, 'errors': 0})
        metric['calls'] += 1
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                if cur.description:
                    result = cur.fetchone() if one else cur.fetchall()
                else:
                    result = cur.lastrowid
            self.last_success = time.monotonic()
            return result
        except Exception as exc:
            metric['errors'] += 1
            logger.error('LG POD MySQL: %s; codigo=%s; consulta=%.1fs; desde_ultimo_sucesso=%.1fs; operacao=%s',
                         type(exc).__name__, error_code(exc), time.monotonic()-started, idle,
                         operation or ' '.join(sql.split()[:5]))
            raise
        finally:
            metric['seconds'] += time.monotonic() - started

    def _acquire_lock(self, conn):
        row = self._sql(conn, 'SELECT GET_LOCK(%s,0) AS ok', (self.lock_name,), True)
        if not row or row['ok'] != 1:
            return False
        wait = self._sql(conn, 'SELECT @@SESSION.wait_timeout AS seconds', one=True)
        seconds = float(wait['seconds'])
        self.interval = min(self.interval, max(0.05, seconds / 3))
        logger.info('LG POD: bloqueio adquirido; wait_timeout efetivo=%.0fs; keepalive a cada %.2fs.',
                    seconds, self.interval)
        return True

    def _verify(self, conn, operation=None):
        row = self._sql(conn, 'SELECT IS_USED_LOCK(%s) = CONNECTION_ID() AS ok',
                        (self.lock_name,), one=True, operation=operation)
        if not row or row['ok'] != 1:
            raise RuntimeError('Bloqueio MySQL perdido; nenhuma nova ação será enviada ao portal.')

    def _account_activity(self, conn, run_id):
        # O lock é do login, inclusive quando o mesmo login é usado com outro transportador.
        rows = self._sql(conn, """SELECT other.id, other.status, other.finalizado_em
            FROM lg_pod_execucoes active_run
            LEFT JOIN lg_pod_execucoes other
                ON LOWER(TRIM(other.portal_user))=LOWER(TRIM(active_run.portal_user))
                AND other.id<>active_run.id
                AND (other.status='EXECUTANDO' OR (
                    other.status NOT IN ('AGUARDANDO','BLOQUEADA')
                    AND other.finalizado_em>=active_run.iniciado_em
                ))
            WHERE active_run.id=%s AND active_run.status='EXECUTANDO'
                AND active_run.portal_user=%s AND active_run.transportador=%s""",
                         (run_id, *self.account), operation='verificar_execucao_ativa')
        if not rows:
            raise RuntimeError('A execução LG POD deixou de estar ativa ou não corresponde à conta bloqueada.')
        return frozenset((row['id'], row['status'], row['finalizado_em']) for row in rows if row['id'] is not None)

    def _run(self):
        conn, locked, pending = None, False, None
        execution_id = baseline = None
        fenced = False

        def recover(exc, operation, *, item_pod=None):
            nonlocal conn, locked, fenced
            if not locked or execution_id is None or error_code(exc) != 2013 or self.stopping.is_set():
                raise exc
            # PyMySQL pode já ter fechado o socket ao reportar 2013.
            if getattr(conn, 'open', True):
                conn.close()
            conn, locked = None, False
            self.last_success = None
            conn = self.factory()
            if self.stopping.is_set():
                raise exc
            locked = self._acquire_lock(conn)
            if not locked:
                raise RuntimeError('Não foi possível readquirir o bloqueio MySQL da conta.') from None
            self._verify(conn, 'verificar_lock_reconexao')
            activity = self._account_activity(conn, execution_id)
            if activity != baseline or any(status == 'EXECUTANDO' for _, status, _ in activity):
                raise RuntimeError('Outra execução LG POD pode ter assumido a conta; continuidade bloqueada.') from None
            # A intenção fica gravada até a confirmação do portal. Isso cobre
            # também o intervalo entre registrar a intenção e iniciar o HTTP.
            if item_pod is None:
                pending_intent = self._sql(conn, """SELECT 1 AS ok FROM lg_pod_itens
                    WHERE execucao_id=%s AND etapa IN ('MAPEAMENTO_SOLICITADO','ENVIO_SOLICITADO')
                    LIMIT 1""", (execution_id,), one=True, operation='verificar_intencoes_pendentes')
            else:
                # A escrita de auditoria só pode reconciliar a própria intenção.
                # Keepalive/assert mantêm a barreira até a resolução.
                pending_intent = self._sql(conn, """SELECT 1 AS ok FROM lg_pod_itens
                    WHERE execucao_id=%s AND pod_id<>%s
                    AND etapa IN ('MAPEAMENTO_SOLICITADO','ENVIO_SOLICITADO') LIMIT 1""",
                    (execution_id, item_pod), one=True, operation='verificar_outras_intencoes')
            if pending_intent and item_pod is None:
                fenced = True
            elif pending_intent:
                raise RuntimeError('Mutação do portal pendente; confira o item antes de retomar.') from None
            if self.stopping.is_set():
                raise exc
            logger.warning('LG POD MySQL: bloqueio e execução verificados após falha em %s.', operation)

        def item_snapshot(run_id, pod_id):
            return self._sql(conn, 'SELECT * FROM lg_pod_itens WHERE execucao_id=%s AND pod_id=%s',
                             (run_id, pod_id), one=True, operation='reconciliar_item')

        def write_item(sql, params):
            # A chave única (execucao_id, pod_id) identifica a escrita exata.
            # Capturar o estado anterior sob o lock antes de enviar o UPSERT.
            run_id, user, carrier, pod_id, filename, nf, serie, key, status, stage, message, stamp = params
            if not locked or run_id != execution_id or self.account != (user, carrier):
                raise RuntimeError('Registro de item sem execução/conta ativa.')
            try:
                self._verify(conn, 'assert_lock')
            except OperationalError as exc:
                recover(exc, 'assert_lock_item', item_pod=pod_id)
            if fenced:
                other = self._sql(conn, """SELECT 1 AS ok FROM lg_pod_itens
                    WHERE execucao_id=%s AND pod_id<>%s
                    AND etapa IN ('MAPEAMENTO_SOLICITADO','ENVIO_SOLICITADO') LIMIT 1""",
                    (execution_id, pod_id), one=True, operation='verificar_outras_intencoes')
                if other or stage in {'MAPEAMENTO_SOLICITADO', 'ENVIO_SOLICITADO'}:
                    raise RuntimeError('Reconciliação pendente; nova intenção bloqueada.')
            try:
                before = item_snapshot(run_id, pod_id)
            except OperationalError as exc:
                recover(exc, 'reconciliar_item', item_pod=pod_id)
                before = item_snapshot(run_id, pod_id)
            if before and (before['portal_user'], before['transportador'], before['arquivo']) != (user, carrier, filename):
                raise RuntimeError('Identidade do item no banco diverge da escrita solicitada.')
            expected = dict(execucao_id=run_id, portal_user=user, transportador=carrier,
                            pod_id=pod_id, arquivo=filename, nf=nf,
                            serie=serie or (before['serie'] if before else ''),
                            chave_nota=key or (before['chave_nota'] if before else ''),
                            status_portal=status, etapa=stage, mensagem=message,
                            atualizado_em=stamp.replace(microsecond=0))
            if before:
                expected['id'] = before['id']
                allowed = {
                    'MAPEAMENTO_SOLICITADO': {'MAPEADO', 'CONFERIR', 'ERRO_CONSULTA'},
                    'ENVIO_SOLICITADO': {'ENVIADO', 'CONFERIR', 'MAPEADO'},
                }
                if before['etapa'] in allowed and (
                    stage not in allowed[before['etapa']]
                    or any(before[field] != expected[field] for field in ('nf', 'serie', 'chave_nota'))
                ):
                    raise RuntimeError('Transição ou identidade de intenção do item divergente.')
            if self.stopping.is_set():
                raise RuntimeError('Conexão LG POD encerrada antes da escrita.')
            try:
                return self._sql(conn, sql, params, operation='item')
            except OperationalError as exc:
                logger.warning('LG POD MySQL: escrita sem confirmação; execução=%s POD=%s etapa=%s codigo=%s.',
                               run_id, pod_id, stage, error_code(exc))
                recover(exc, 'item', item_pod=pod_id)
                after = item_snapshot(run_id, pod_id)
                if after and all(after.get(k) == v for k, v in expected.items()):
                    logger.warning('LG POD [%s]: escrita do item %s confirmada após reconexão; etapa=%s.', run_id, pod_id, stage)
                    return after['id']
                if after != before:
                    raise RuntimeError('Estado do item divergiu durante a reconciliação; nenhuma escrita será repetida.') from exc
                if self.stopping.is_set():
                    raise exc
                # A escrita não aparece e o estado anterior foi comprovado.
                # Repetir apenas o UPSERT de auditoria, nunca a chamada LG.
                result = self._sql(conn, sql, params, operation='item_reconciliado')
                logger.warning('LG POD [%s]: registro do item %s recuperado; etapa=%s.', run_id, pod_id, stage)
                return result

        def verify(operation):
            try:
                self._verify(conn, operation)
            except OperationalError as exc:
                recover(exc, operation)

        try:
            conn = self.factory()  # Criada, usada e fechada nesta mesma thread.
            self.ready.set_result(True)
            while not self.stopping.is_set():
                try:
                    job = self.jobs.get(timeout=self.interval if locked else 0.5)
                except queue.Empty:
                    if locked:
                        verify('keepalive')
                    continue
                if job is None:
                    break
                kind, sql, params, one, operation, active_run, pending = job
                if kind == 'lock':
                    locked = self._acquire_lock(conn)
                    result = locked
                elif kind == 'assert':
                    if not locked:
                        raise RuntimeError('Bloqueio de execução não adquirido.')
                    verify('assert_lock')
                    if fenced:
                        unresolved = self._sql(conn, """SELECT 1 AS ok FROM lg_pod_itens
                            WHERE execucao_id=%s AND etapa IN ('MAPEAMENTO_SOLICITADO','ENVIO_SOLICITADO')
                            LIMIT 1""", (execution_id,), one=True, operation='verificar_intencoes_pendentes')
                        if unresolved:
                            pending.set_exception(MutationRecoveryRequired('Mutação do portal pendente; reconciliação necessária.'))
                            pending = None
                            continue
                        fenced = False
                    result = None
                elif operation == 'item' and active_run == execution_id and execution_id is not None:
                    result = write_item(sql, params)
                    if fenced and params[9] not in {'MAPEAMENTO_SOLICITADO', 'ENVIO_SOLICITADO'}:
                        fenced = bool(self._sql(conn, """SELECT 1 AS ok FROM lg_pod_itens
                            WHERE execucao_id=%s AND etapa IN ('MAPEAMENTO_SOLICITADO','ENVIO_SOLICITADO')
                            LIMIT 1""", (execution_id,), one=True, operation='verificar_intencoes_pendentes'))
                else:
                    if operation == 'item':
                        if not locked or fenced:
                            raise RuntimeError('Registro de item sem bloqueio válido.')
                        verify('assert_lock')
                    try:
                        result = self._sql(conn, sql, params, one, operation=operation)
                    except OperationalError as exc:
                        if not active_run or active_run != execution_id or operation not in {'unresolved', 'previous', 'progresso'}:
                            raise
                        recover(exc, operation)
                        if operation == 'progresso':
                            current = self._sql(conn, 'SELECT status,mensagem,finalizado_em FROM lg_pod_execucoes WHERE id=%s',
                                                (active_run,), one=True, operation='reconciliar_progresso')
                            if not current or current['status'] != 'EXECUTANDO' or current['finalizado_em'] is not None:
                                raise RuntimeError('Estado da execução divergiu durante a reconciliação do progresso.') from exc
                            if current['mensagem'] == params[1]:
                                result = None
                            elif not self.stopping.is_set():
                                result = self._sql(conn, sql, params, one, operation='progresso_reconciliado')
                            else:
                                raise exc
                        else:
                            result = self._sql(conn, sql, params, one, operation=operation)
                    if operation == 'progresso' and execution_id is None and locked and self.account:
                        baseline = self._account_activity(conn, active_run)
                        execution_id = active_run
                pending.set_result(result)
                pending = None
        except BaseException as exc:
            self.failure = exc
            if not self.ready.done():
                self.ready.set_exception(exc)
            if pending is not None and not pending.done():
                pending.set_exception(exc)
        finally:
            with self.submission_lock:
                self.stopping.set()
            if conn is not None:
                if locked and self.failure is None:
                    try:
                        self._sql(conn, 'SELECT RELEASE_LOCK(%s)', (self.lock_name,))
                    except Exception as exc:
                        # A limpeza nunca substitui a falha da execução.
                        logger.warning('LG POD: falha ao liberar bloqueio (%s, codigo=%s).',
                                       type(exc).__name__, error_code(exc))
                try:
                    conn.close()
                except Exception:
                    logger.warning('LG POD: conexão não pôde ser fechada normalmente.')
            if self.account:
                for label, metric in sorted(self.sql_metrics.items()):
                    logger.warning('LG POD PERF SQL operacao=%s chamadas=%d erros=%d total_s=%.2f media_s=%.3f',
                                   label, metric['calls'], metric['errors'], metric['seconds'],
                                   metric['seconds'] / metric['calls'])
            while True:
                try:
                    job = self.jobs.get_nowait()
                except queue.Empty:
                    break
                if job is not None and not job[-1].done():
                    job[-1].set_exception(self.failure or RuntimeError('Conexão LG POD encerrada.'))

    def request(self, kind, sql='', params=(), one=False, *, operation=None, active_run=None):
        future = Future()
        with self.submission_lock:
            if self.failure is not None:
                raise self.failure
            if self.stopping.is_set():
                raise RuntimeError('Conexão LG POD encerrada.')
            self.jobs.put((kind, sql, params, one, operation, active_run, future))
        try:
            return future.result(timeout=self.timeout)
        except FutureTimeout:
            self.stopping.set()
            raise RuntimeError('Tempo limite de comunicação com a thread MySQL atingido; execução interrompida.') from None

    def close(self):
        self.stopping.set()
        self.jobs.put(None)
        self.thread.join(timeout=1.0)
