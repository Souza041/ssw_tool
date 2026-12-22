"""Encerramento do agente Windows: saída normal, fim de sessão e processos filhos."""
from __future__ import annotations

import logging
import os
import time


WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
ENDSESSION_CLOSEAPP = 0x00000001  # Restart Manager (instalador), não logoff/desligamento.

# O Windows considera o aplicativo travado após 5 s sem resposta ao fim de sessão.
SESSION_END_BUDGET = 4.0
TASK_GRACE = 1.5
IDLE_JOIN_SECONDS = 120.0

_log = logging.getLogger(__name__)
_job_handle = None


def contain_child_processes() -> bool:
    """Prende os filhos deste processo (driver e Chromium) a um Job Object.

    O Windows encerra o grupo quando o agente termina, por qualquer motivo. Só
    descendentes deste processo entram no job: navegadores do usuário e de outros
    aplicativos nunca são localizados, enumerados ou encerrados.
    """
    global _job_handle
    if os.name != "nt" or _job_handle is not None:
        return _job_handle is not None
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("Basic", BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel32.CreateJobObjectW(None, None)
    limits = ExtendedLimits()
    limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not job or not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            or not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())):
        _log.warning("Contencao de processos filhos indisponivel erro=%s", ctypes.get_last_error())
        if job:
            kernel32.CloseHandle(job)
        return False
    _job_handle = job  # Mantido aberto até o fim do processo.
    return True


def prioritize_session_end() -> None:
    """Recebe o fim de sessão antes do Chromium, que senão fecharia no meio de uma tarefa."""
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetProcessShutdownParameters(0x3FF, 0)


def drain(runtime, worker, *, idle_timeout: float = IDLE_JOIN_SECONDS) -> bool:
    """Saída normal: conclui a tarefa em andamento, cancela login pendente e fecha o Chromium."""
    from ssw import browser_transport

    runtime.stop_event.set()
    browser_transport.cancel_pending_logins()
    deadline = time.monotonic() + idle_timeout
    while worker is not None and worker.is_alive():
        if runtime.current_task:
            deadline = time.monotonic() + idle_timeout
        elif time.monotonic() >= deadline:
            break
        worker.join(0.2)
    closed = browser_transport.shutdown_browsers(15)
    stopped = worker is None or not worker.is_alive()
    _log.info("Encerramento concluido worker=%s chromium=%s", stopped, closed)
    return stopped and closed


def end_session(runtime, worker, *, budget: float = SESSION_END_BUDGET, exit_process=os._exit) -> None:
    """Fim de sessão do Windows: encerra dentro do prazo, sem deixar filhos vivos.

    Com tarefa ativa, o Chromium não é fechado por baixo dela: isso faria o handler
    registrar uma falha e invalidaria o checkpoint da OP930. O processo termina de uma
    vez e a retomada usa o último estado durável, como em uma queda de energia.
    """
    from ssw import browser_transport

    deadline = time.monotonic() + budget
    runtime.stop_event.set()
    task_deadline = time.monotonic() + min(TASK_GRACE, budget)
    while runtime.current_task and time.monotonic() < task_deadline:
        time.sleep(0.05)
    task = runtime.current_task
    closed = False
    if not task:
        browser_transport.cancel_pending_logins()
        if worker is not None and worker.is_alive():
            worker.join(max(0.0, min(1.0, deadline - time.monotonic())))
        # Uma tarefa pode ter sido recebida enquanto o polling terminava.
        task = runtime.current_task
        if not task:
            closed = browser_transport.shutdown_browsers(max(0.0, deadline - time.monotonic()))
    _log.info("Fim de sessao do Windows tarefa=%s chromium_fechado=%s", task or "-", closed)
    for handler in _log.handlers:
        handler.flush()
    exit_process(0)


class SessionEndHandler:
    """Traduz as mensagens de fim de sessão recebidas pela janela principal."""

    def __init__(self, runtime, worker, *, finish=end_session) -> None:
        self.runtime, self.worker, self.finish = runtime, worker, finish

    def handle(self, message: int, wparam: int, lparam: int) -> int | None:
        if message == WM_QUERYENDSESSION:
            # O instalador espera a tarefa; logoff e desligamento nunca são bloqueados.
            return 0 if lparam & ENDSESSION_CLOSEAPP and self.runtime.current_task else 1
        if message == WM_ENDSESSION:
            if wparam:
                self.finish(self.runtime, self.worker)
            return 0
        return None


def wait_process_exit(pid: int, timeout: float) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 87  # O processo já não existe.
    try:
        return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
    finally:
        kernel32.CloseHandle(handle)
