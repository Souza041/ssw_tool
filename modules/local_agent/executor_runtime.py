"""Instância única e log rotativo do executor central Windows.

O mutex nomeado é criado pelo próprio interpretador que executa o agente, por
isso protege também execuções iniciadas manualmente fora do Agendador. É único
por máquina e é adquirido antes de abrir o log rotativo: uma segunda instância
nunca escreve nem rotaciona o arquivo da instância ativa.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading

ERROR_ALREADY_EXISTS = 183
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 10
EXECUTOR_MUTEX_NAME = "Global\\NexusLocalAgentExecutorCentral"


class AlreadyRunningError(RuntimeError):
    pass


def acquire_single_instance(name: str = EXECUTOR_MUTEX_NAME, *, kernel32=None):
    """Retorna o handle do mutex; mantê-lo vivo enquanto o processo executa.

    Falha fechada: se o mutex existir ou não puder ser aberto (por exemplo,
    criado por outra conta sem permissão de acesso), outra instância é assumida.
    """
    if kernel32 is None:
        if sys.platform != "win32":
            raise RuntimeError("Instância única do executor suportada apenas no Windows.")
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        get_last_error = ctypes.get_last_error
    else:
        get_last_error = kernel32.get_last_error
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise AlreadyRunningError("Mutex do executor inacessível; outra instância provável.")
    if get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        raise AlreadyRunningError("Outra instância do executor central já está ativa.")
    return handle


class _LogStream:
    """Encaminha stdout/stderr para o log rotativo, linha a linha."""

    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buffer = ""
        self._local = threading.local()

    def write(self, text: str) -> int:
        if getattr(self._local, "busy", False):
            return len(text)
        self._local.busy = True
        try:
            self._buffer += text
            *lines, self._buffer = self._buffer.split("\n")
            for line in lines:
                if line.strip():
                    self._logger.log(self._level, line.rstrip())
        finally:
            self._local.busy = False
        return len(text)

    def flush(self) -> None:
        if self._buffer.strip():
            pending, self._buffer = self._buffer, ""
            self._logger.log(self._level, pending.rstrip())

    def isatty(self) -> bool:
        return False


def configure_file_logging(path: Path) -> RotatingFileHandler:
    """Um único arquivo rotativo para logging, stdout, stderr e exceções."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.raiseExceptions = False
    logging.captureWarnings(True)
    sys.stdout = _LogStream(logging.getLogger("stdout"), logging.INFO)
    sys.stderr = _LogStream(logging.getLogger("stderr"), logging.ERROR)

    def log_uncaught(exc_type, exc, tb):
        logging.getLogger("executor").critical("Exceção não tratada", exc_info=(exc_type, exc, tb))

    def log_thread(args):
        if args.exc_type is not SystemExit:
            logging.getLogger("executor").critical(
                "Exceção não tratada na thread %s", getattr(args.thread, "name", "?"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )

    sys.excepthook = log_uncaught
    threading.excepthook = log_thread
    return handler
