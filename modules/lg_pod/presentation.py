"""Dados de apresentação derivados do relatório; não altera a execução."""
from datetime import date, datetime
import html
import re
from .repository import now

ACTIVE = {'AGUARDANDO', 'EXECUTANDO'}
LABELS = {
    'AGUARDANDO': 'Na fila', 'EXECUTANDO': 'Em andamento', 'CONCLUIDA': 'Concluída',
    'COM_PENDENCIAS': 'Concluída com pendências', 'ERRO': 'Interrompida por erro',
    'INTERROMPIDA': 'Interrompida', 'BLOQUEADA': 'Outra execução em andamento',
    'ENVIADO': 'Enviado', 'SIMULADO': 'Consultado', 'IGNORADO': 'Ignorado',
    'CONFERIR': 'Conferir no portal', 'ERRO_CONSULTA': 'Erro na consulta',
    'MAPEADO': 'Mapeado', 'CONSULTANDO': 'Consultando',
    'MAPEAMENTO_SOLICITADO': 'Mapeando', 'ENVIO_SOLICITADO': 'Enviando',
    'LIBERADO': 'Liberado após conferência',
}


def clean_message(value):
    # O portal produz referências numéricas sem ponto e vírgula (&#010).
    value = re.sub(r'&#0*(?:10|13);?', ' ', str(value or ''))
    return ' '.join(html.unescape(value).split())


def stamp(value):
    if value is None:
        return '—'
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    return value.strftime('%d/%m/%Y %H:%M:%S')


def clock(value):
    return stamp(value).split(' ')[-1]


def day(value):
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            return value
    return value.strftime('%d/%m/%Y') if value else '—'


def duration(run):
    start = run.get('iniciado_em')
    if not isinstance(start, datetime):
        return '—'
    end = run.get('finalizado_em') or now()
    seconds = max(0, int((end - start).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}'


def overview(report):
    r, c = report['run'], report['counts']
    active = r['status'] in ACTIVE
    message = r.get('mensagem', '')
    match = re.search(r'comprovante\s+(\d+)/(\d+)', message)
    scope = re.search(r'\| Fila POD: (\d+)/(\d+) examinados, (\d+) históricos, '
                      r'(\d+) conflitos, cobertura (completa|incompleta)\.', message)
    historical = conflicts = planned = None
    coverage = None
    if scope:
        done, planned, historical, conflicts = map(int, scope.groups()[:4])
        coverage = scope[5]
        total = planned if coverage == 'completa' and done <= planned else None
    else:
        # Mensagens antigas não medem quantos PODs da fila foram examinados.
        total = None
        done = None
    percent = (done * 100 // total if total else 100) if total is not None else None
    nf = re.search(r'Consultando NF\s+(\d+)', message)
    return dict(active=active, done=done, total=total, percent=percent,
                current_nf=nf[1] if nf else '', duration=duration(r),
                planned=planned, historical=historical, conflicts=conflicts,
                coverage=coverage, consolidated=sum(c.values()),
                position=int(match[1]) if match else None)
