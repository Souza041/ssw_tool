"""Cada intenção de escrita é persistida ANTES da chamada ao portal."""
from contextlib import contextmanager
import logging
import threading
import uuid
from .config import validate_period, Settings
from .repository import Repository
from .db_worker import MutationRecoveryRequired, error_code, safe_error_message
from .portal import COVERAGE_WARNING, PaginationChanged, Portal, RecoverablePortalError
from .parser import eligibility, invoice_from_filename, Row

logger = logging.getLogger(__name__)
# Etapas anteriores a qualquer envio permitem nova consulta; demais são conservadoras.
UNCERTAIN = {'MAPEAMENTO_SOLICITADO', 'ENVIO_SOLICITADO', 'CONFERIR'}


def failure_detail(exc, settings):
    text = str(exc)
    for secret in (getattr(settings, 'password', ''), getattr(settings, 'proxy_password', '')):
        if secret:
            text = text.replace(secret, '[redigido]')
    if '<html' in text.lower() or '<?xml' in text.lower():
        text = 'Resposta do portal inválida; conteúdo omitido.'
    return type(exc).__name__ + ': ' + safe_error_message(RuntimeError(text))


def restore_session(repo, portal):
    # Se o banco ou a exclusividade da conta falharem, não prosseguir.
    repo.assert_lock()
    portal.reconnect()
    repo.assert_lock()


def read_with_reconnect(repo, portal, action, *args):
    try:
        return action(*args)
    except RecoverablePortalError:
        restore_session(repo, portal)
        return action(*args)


def mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc, *, approval=False, before_dispatch=False):
    before_post = before_dispatch or getattr(portal, 'mutation_attempted', None) is False
    operation = 'Envio' if approval else 'Mapeamento'
    if before_post:
        stage = 'MAPEADO' if approval else 'ERRO_CONSULTA'
        message = operation + ' não iniciado: falha antes do POST de alteração. '
    else:
        stage = 'CONFERIR'
        message = operation + ' sem confirmação. Conferir no portal antes de repetir. '
    message += 'Causa: ' + failure_detail(exc, settings)
    # Registrar a causa antes de tentar gravar; falha no banco não pode escondê-la.
    logger.error('LG POD %s POD %s NF %s: %s', run_id, current.pod_id, nf, message)
    try:
        repo.item(run_id, settings, current, nf, stage, message, invoice)
    except Exception as journal_exc:
        logger.error('LG POD: falha ao registrar item: %s', failure_detail(journal_exc, settings))
        raise RuntimeError(message + ' Não foi possível atualizar o item no banco.') from exc
    if isinstance(exc, (RecoverablePortalError, MutationRecoveryRequired)):
        # O comprovante está isolado de forma durável. Mesmo que o portal
        # ainda mostre MAPPED ou PENDING, não repetir a alteração incerta.
        restore_session(repo, portal)
        return
    raise RuntimeError(message) from exc


def matching_mapped(pod, nf, carrier):
    mapped = pod.values.get('NOTAS_MAPEADAS', '')
    return (pod.status == 'MAPPED' and pod.values.get('POD_STATUS') == '2'
            and pod.values.get('P_CARR_CD') == carrier
            and mapped.strip() == nf)


def process(repo, portal, run_id, settings, start, end, dry_run, progress=lambda message: None):
    progress('Consultando comprovantes e carregando páginas.')
    try:
        rows = read_with_reconnect(repo, portal, portal.search, start, end)
        pagination_issue = getattr(portal, 'pagination_issue', None)
    except PaginationChanged as exc:
        rows = []
        pagination_issue = exc
    if isinstance(portal, Portal):
        portal.pods_found = len(rows)
    problems = pagination_issue is not None
    visible_ids = {row.pod_id for row in rows}
    pending_ids = set(pagination_issue.pending_ids) - visible_ids if pagination_issue is not None else set()
    # Pendências antigas fora da consulta entram no relatório atual, mas
    # nunca na fila de mutações. Contar pelo mesmo POD usado no upsert.
    historical = {old['pod_id']: old for old in repo.unresolved(settings.user, settings.carrier, run_id)
                  if old['pod_id'] not in visible_ids}
    pending_ids.difference_update(historical)
    examined = 0
    report_progress = progress

    def progress(message):
        coverage = 'incompleta' if pagination_issue or getattr(portal, 'coverage_warning', None) else 'completa'
        report_progress(
            f'{message} | Fila POD: {examined}/{len(visible_ids)} examinados, '
            f'{len(historical)} históricos, {len(pending_ids)} conflitos, cobertura {coverage}.'
        )

    @contextmanager
    def examining(position):
        nonlocal examined
        yield
        # Inclui descartes e pendências decididos nesta passagem, mas não uma
        # tentativa interrompida antes de concluir o tratamento do item.
        examined = position
        if isinstance(portal, Portal):
            portal.pods_examined = examined
        progress(f'Comprovante {examined}/{len(visible_ids)} examinado.')

    progress(f'{len(rows)} comprovantes encontrados; conferindo histórico.')
    if pagination_issue is not None:
        progress(f'{COVERAGE_WARNING} {pagination_issue}')
    for old in historical.values():
        missing = Row('pod', {'ID_POD': old['pod_id'], 'IMAGE_NAME': old['arquivo'],
                              'STATUS': 'A_CONFERIR'})
        repo.item(run_id, settings, missing, old['nf'],
                  'MAPEADO' if old['etapa'] == 'MAPEADO' else 'CONFERIR',
                  'POD de execução anterior fora desta consulta. Inclua o período original para conferir ou retomar.',
                  Row('invoice', {'KEY_CODE': old['chave_nota'], 'LD_NF_SERIE': old['serie']}))
        problems = True
    for pod_id in sorted(pending_ids):
        repo.item(run_id, settings, Row('pod', {'ID_POD': pod_id}), '', 'ERRO_CONSULTA',
                  'Identidade ou seleção conflitante na paginação. Conferir comprovante no portal.')
    prepare = getattr(portal, 'prepare_pod_search', None)
    if callable(prepare):
        # Agrupar dias na ordem da primeira ocorrência, preservando a ordem
        # interna de cada dia. A fila de descoberta continua única e global.
        groups = {}
        for row in rows:
            period = portal.pod_search_period(row, start, end)
            groups.setdefault(period, []).append(row)
        rows = [row for group in groups.values() for row in group]
    for position, original in enumerate(rows, 1):
        with examining(position):
            nf, reason = eligibility(original, settings.carrier)
            previous = repo.previous(settings.user, settings.carrier, original.pod_id, run_id)
            resume = (previous and previous['etapa'] == 'MAPEADO'
                      and original.filename == previous['arquivo']
                      and matching_mapped(original, previous['nf'], settings.carrier))
            # Um resultado incerto não desaparece do relatório só porque o status mudou.
            if previous and previous['etapa'] in UNCERTAIN:
                repo.item(run_id, settings, original, previous['nf'], 'CONFERIR',
                          'Tentativa anterior sem confirmação conclusiva. Conferir no portal antes de repetir.')
                problems = True
                continue
            if previous and previous['etapa'] == 'ENVIADO':
                repo.item(run_id, settings, original, previous['nf'], 'IGNORADO',
                          'Já enviado para aprovação em uma execução anterior.')
                continue
            if previous and previous['etapa'] == 'MAPEADO' and not resume:
                repo.item(run_id, settings, original, previous['nf'], 'CONFERIR',
                          'Mapeamento anterior diverge do estado atual. Conferir antes de realizar outra ação.')
                problems = True
                continue
            if not nf and not resume:
                repo.item(run_id, settings, original, '', 'IGNORADO', reason)
                continue
            if resume:
                nf = previous['nf']
            if not dry_run and callable(prepare):
                try:
                    read_with_reconnect(repo, portal, prepare, original, start, end)
                except PaginationChanged as exc:
                    repo.item(run_id, settings, original, nf, 'MAPEADO' if resume else 'ERRO_CONSULTA',
                              f'Consulta do dia incompleta. {COVERAGE_WARNING} {exc}',
                              Row('invoice', {'KEY_CODE': previous['chave_nota'], 'LD_NF_SERIE': previous['serie']}) if resume else None)
                    problems = True
                    continue
            if not dry_run and (resume or not callable(prepare)):
                # Retomada exige leitura nova do vínculo. Clientes legados
                # mantêm a revalidação anterior.
                try:
                    current = read_with_reconnect(repo, portal, portal.refresh_pod, original.pod_id)
                except PaginationChanged as exc:
                    repo.item(run_id, settings, original, nf, 'MAPEADO' if resume else 'ERRO_CONSULTA',
                              f'Comprovante não pôde ser revalidado. {COVERAGE_WARNING} {exc}',
                              Row('invoice', {'KEY_CODE': previous['chave_nota'], 'LD_NF_SERIE': previous['serie']}) if resume else None)
                    problems = True
                    continue
            else:
                current = original
            if not current or current.filename != original.filename:
                repo.item(run_id, settings, original, nf, 'ERRO_CONSULTA',
                          'Comprovante ausente ou alterado desde a consulta inicial.')
                problems = True
                continue
            if resume:
                if not matching_mapped(current, nf, settings.carrier):
                    repo.item(run_id, settings, current, nf, 'CONFERIR', 'Mapeamento anterior não coincide com o portal.')
                    problems = True
                    continue
                invoice = Row('invoice', {'KEY_CODE': previous['chave_nota'], 'LD_NF_NO': nf,
                                          'LD_NF_SERIE': previous['serie']})
                if dry_run:
                    repo.item(run_id, settings, current, nf, 'SIMULADO',
                              'Retomada possível: mapeamento confirmado, falta enviar para aprovação.', invoice)
                    continue
            else:
                fresh_nf, fresh_reason = eligibility(current, settings.carrier)
                if fresh_nf != nf:
                    repo.item(run_id, settings, current, nf, 'IGNORADO', fresh_reason or 'Identidade da NF alterada.')
                    continue
                progress(f'Consultando NF {nf} — comprovante {position}/{len(rows)}.')
                repo.item(run_id, settings, current, nf, 'CONSULTANDO', 'Consultando a identidade da NF no portal.')
                try:
                    invoice = read_with_reconnect(repo, portal, portal.find_invoice, nf)
                except ValueError as exc:
                    repo.item(run_id, settings, current, nf, 'ERRO_CONSULTA', str(exc))
                    problems = True
                    continue
                if dry_run:
                    repo.item(run_id, settings, current, nf, 'SIMULADO',
                              'NF única encontrada. Nenhum mapeamento ou envio realizado.', invoice)
                    continue
                repo.item(run_id, settings, current, nf, 'MAPEAMENTO_SOLICITADO',
                          'Intenção registrada antes de clicar em Mapear.', invoice)
                try:
                    repo.assert_lock()
                except MutationRecoveryRequired as exc:
                    mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc, before_dispatch=True)
                    problems = True
                    continue
                try:
                    message = portal.map(current, invoice)
                except PaginationChanged as exc:
                    if portal.mutation_attempted is not False:
                        mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc)
                    repo.item(run_id, settings, current, nf, 'ERRO_CONSULTA',
                              f'Mapeamento não iniciado. {COVERAGE_WARNING} {exc}', invoice)
                    problems = True
                    continue
                except Exception as exc:
                    mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc)
                    problems = True
                    continue
                repo.item(run_id, settings, current, nf, 'MAPEADO', message, invoice)
                # Se a consulta falhar aqui, MAPEADO permanece gravado e permite retomada.
                try:
                    current = read_with_reconnect(repo, portal, portal.refresh_pod, original.pod_id)
                except PaginationChanged as exc:
                    repo.item(run_id, settings, current, nf, 'MAPEADO',
                              f'Mapeamento confirmado; aprovação pendente. {COVERAGE_WARNING} {exc}', invoice)
                    problems = True
                    continue
                if not current or not matching_mapped(current, nf, settings.carrier):
                    repo.item(run_id, settings, original, nf, 'CONFERIR',
                              'Portal retornou sucesso, mas o vínculo MAPPED com a NF não pôde ser confirmado.', invoice)
                    problems = True
                    continue
            repo.item(run_id, settings, current, nf, 'ENVIO_SOLICITADO',
                      'Intenção registrada antes de enviar para aprovação.', invoice)
            try:
                repo.assert_lock()
            except MutationRecoveryRequired as exc:
                mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc, approval=True, before_dispatch=True)
                problems = True
                continue
            try:
                message = portal.approve(current)
            except Exception as exc:
                mutation_failure(repo, portal, run_id, settings, current, nf, invoice, exc, approval=True)
                problems = True
                continue
            repo.item(run_id, settings, current, nf, 'ENVIADO', message + ' — enviado para aprovação LG.', invoice)
    return problems or bool(getattr(portal, 'coverage_warning', None))


def execute(run_id, settings, start, end, dry_run, repo_factory=Repository, portal_factory=Portal):
    last_progress = ''
    try:
        with repo_factory(account=(settings.user, settings.carrier)) as repo:
            if not repo.lock():
                repo.run_status(run_id, 'BLOQUEADA', f'Já existe uma execução LG POD em andamento para {settings.operation}.', True)
                return
            repo.interrupt_old(run_id)
            settings.validate(real=not dry_run)
            validate_period(start, end)
            def progress(message):
                nonlocal last_progress
                last_progress = message
                logger.info('LG POD [%s] %s: %s', getattr(settings, 'operation', 'SC'), run_id[:8], message)
                repo.run_status(run_id, 'EXECUTANDO', message)

            def retry_progress(message):
                # Preservar NF, posição e total conhecidos durante a espera.
                repo.run_status(run_id, 'EXECUTANDO', last_progress + ' | ' + message)

            progress('Iniciando cliente HTTP requests.')
            with portal_factory(settings) as portal:
                if isinstance(portal, Portal):
                    portal.run_metrics = (run_id, start, end, 'consulta' if dry_run else 'envio')
                portal.on_retry = retry_progress
                portal.before_mutation = repo.assert_lock
                try:
                    progress('Autenticando no portal LG.')
                    try:
                        portal.login()
                    except RecoverablePortalError:
                        restore_session(repo, portal)
                    problems = process(repo, portal, run_id, settings, start, end, dry_run, progress)
                finally:
                    log_performance = getattr(portal, 'log_performance', None)
                    if callable(log_performance):
                        log_performance()
            message = ('Simulação sem alterações no portal.' if dry_run else
                       'Processamento encerrado com pendências.' if problems else 'Processamento finalizado.')
            coverage = getattr(portal, 'coverage_warning', None)
            if coverage:
                message += f' {COVERAGE_WARNING} {coverage}'
            if ' | Fila POD: ' in last_progress:
                message += ' | Fila POD: ' + last_progress.split(' | Fila POD: ', 1)[1]
            repo.run_status(run_id, 'COM_PENDENCIAS' if problems else 'CONCLUIDA', message, True)
    except Exception as exc:
        code = error_code(exc)
        logger.error('LG POD: execução %s interrompida (%s, codigo=%s). Causa: %s',
                     run_id, type(exc).__name__, code, failure_detail(exc, settings))
        if code is not None:
            safe = f'Falha MySQL {code} ({type(exc).__name__}). Execução interrompida sem repetição automática.'
        else:
            safe = str(exc) if isinstance(exc, (ValueError, RuntimeError)) and not any(
                token in str(exc) for token in [settings.password, 'http', '<html'] if token
            ) else 'Falha de conexão ou do portal. Consulte as etapas registradas e verifique o ambiente.'
        # A conexão de execução foi encerrada. Uma conexão NOVA serve somente
        # para atualizar o estado deste run_id; não retoma o lote nem pega lock.
        try:
            with repo_factory() as recovery:
                if ' | Fila POD: ' in last_progress:
                    safe = safe[:750] + ' | Fila POD: ' + last_progress.split(' | Fila POD: ', 1)[1]
                recovery.run_status(run_id, 'ERRO', safe[:1000], True)
        except Exception as status_exc:
            logger.error('LG POD: não foi possível registrar ERRO para %s (%s, codigo=%s). '
                         'A falha original foi %s, codigo=%s; nenhuma operação será repetida.',
                         run_id, type(status_exc).__name__, error_code(status_exc), type(exc).__name__, code)



def _start_profiles(start, end, dry_run, actor, background, profiles, parallel):
    validate_period(start, end)
    settings_list = [Settings.from_env(profile) for profile in profiles]
    if not settings_list:
        raise ValueError('Selecione ao menos uma operação.')
    for settings in settings_list:
        settings.validate(real=not dry_run)
    logins = [settings.user.strip().casefold() for settings in settings_list]
    if len(set(logins)) != len(logins):
        raise ValueError('Os perfis selecionados devem usar logins distintos. Nenhuma execução foi iniciada.')
    jobs = [(str(uuid.uuid4()), settings) for settings in settings_list]
    created = []
    try:
        with Repository() as repo:
            for run_id, settings in jobs:
                repo.create_run(run_id, settings, start, end, dry_run, actor)
                created.append(run_id)
    except Exception:
        # Sem iniciar o portal até todas as configurações/linhas serem preparadas.
        try:
            with Repository() as recovery:
                for run_id in created:
                    recovery.run_status(run_id, 'ERRO', 'Falha ao preparar o grupo de execuções; nenhum portal foi iniciado.', True)
        except Exception:
            logger.error('LG POD: falha ao registrar a preparação incompleta do grupo.')
        raise

    def launch_one(run_id, settings):
        execute(run_id, settings, start, end, dry_run)

    def run_sequence():
        for run_id, settings in jobs:
            launch_one(run_id, settings)

    threads = []
    if parallel:
        for run_id, settings in jobs:
            try:
                thread = threading.Thread(target=launch_one, args=(run_id, settings),
                    daemon=background, name='lg-pod-' + settings.operation + '-' + run_id[:8])
                thread.start()
                threads.append(thread)
            except Exception:
                with Repository() as recovery:
                    recovery.run_status(run_id, 'ERRO', 'Não foi possível iniciar a thread desta operação.', True)
        if not background:
            for thread in threads:
                thread.join()
    elif background:
        threading.Thread(target=run_sequence, daemon=True, name='lg-pod-sequencia').start()
    else:
        run_sequence()
    return [run_id for run_id, _ in jobs]


def start_execution(start, end, dry_run=True, actor='web', background=True, profile='SC'):
    return _start_profiles(start, end, dry_run, actor, background, (profile,), parallel=False)[0]


def start_group(start, end, dry_run=True, actor='web', background=True, parallel=True, profiles=None):
    # Compatibilidade: AMBAS continua sendo SC+PR; TODAS passa as três explicitamente.
    selected = ('SC', 'PR') if profiles is None else tuple(profiles)
    return _start_profiles(start, end, dry_run, actor, background, selected, parallel)
