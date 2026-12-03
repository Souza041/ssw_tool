import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from modules.local_agent import executor_runtime as runtime


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT_ROOT / "scripts" / "nexus_local_agent_windows.py"


class FakeKernel32:
    def __init__(self, handle=101, last_error=0):
        self.handle = handle
        self.last_error = last_error
        self.closed = []
        self.names = []

    def CreateMutexW(self, _attrs, _owner, name):
        self.names.append(name)
        return self.handle

    def get_last_error(self):
        return self.last_error

    def CloseHandle(self, handle):
        self.closed.append(handle)


class SingleInstanceTests(unittest.TestCase):
    def test_default_mutex_is_global_and_unique_per_machine(self):
        self.assertEqual(runtime.EXECUTOR_MUTEX_NAME, "Global\\NexusLocalAgentExecutorCentral")
        kernel = FakeKernel32()
        runtime.acquire_single_instance(kernel32=kernel)
        self.assertEqual(kernel.names, [runtime.EXECUTOR_MUTEX_NAME])

    def test_first_instance_keeps_handle(self):
        kernel = FakeKernel32()
        self.assertEqual(runtime.acquire_single_instance("Local\\teste", kernel32=kernel), 101)
        self.assertEqual(kernel.closed, [])

    def test_existing_mutex_is_rejected_and_handle_closed(self):
        kernel = FakeKernel32(last_error=runtime.ERROR_ALREADY_EXISTS)
        with self.assertRaises(runtime.AlreadyRunningError):
            runtime.acquire_single_instance("Local\\teste", kernel32=kernel)
        self.assertEqual(kernel.closed, [101])

    def test_inaccessible_mutex_fails_closed(self):
        with self.assertRaises(runtime.AlreadyRunningError):
            runtime.acquire_single_instance("Local\\teste", kernel32=FakeKernel32(handle=None))

    @unittest.skipUnless(sys.platform == "win32", "mutex nomeado do Windows")
    def test_real_mutex_blocks_second_acquire_and_frees_after_close(self):
        import ctypes

        name = f"Local\\NexusTeste-{os.getpid()}-{threading.get_ident()}"
        handle = runtime.acquire_single_instance(name)
        try:
            with self.assertRaises(runtime.AlreadyRunningError):
                runtime.acquire_single_instance(name)
        finally:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
        again = runtime.acquire_single_instance(name)
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(again))


class FileLoggingTests(unittest.TestCase):
    def setUp(self):
        self.saved = (sys.stdout, sys.stderr, sys.excepthook, threading.excepthook,
                      logging.raiseExceptions, logging.getLogger().level)
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "logs" / "executor.log"

    def tearDown(self):
        root = logging.getLogger()
        if getattr(self, "handler", None):
            root.removeHandler(self.handler)
            self.handler.close()
        logging.captureWarnings(False)
        (sys.stdout, sys.stderr, sys.excepthook, threading.excepthook,
         logging.raiseExceptions, level) = self.saved
        root.setLevel(level)
        self.tmp.cleanup()

    def read(self):
        self.handler.flush()
        return self.path.read_text(encoding="utf-8")

    def test_logging_stdout_stderr_and_exceptions_share_rotating_file(self):
        self.handler = runtime.configure_file_logging(self.path)
        self.assertEqual(self.handler.maxBytes, runtime.LOG_MAX_BYTES)
        self.assertEqual(self.handler.backupCount, runtime.LOG_BACKUP_COUNT)
        logging.getLogger("modules.teste").info("mensagem de log")
        print("saida padrao")
        sys.stderr.write("erro parcial ")
        sys.stderr.write("concluido\n")
        try:
            raise ValueError("falha simulada")
        except ValueError:
            sys.excepthook(*sys.exc_info())
        content = self.read()
        self.assertIn("INFO modules.teste mensagem de log", content)
        self.assertIn("INFO stdout saida padrao", content)
        self.assertIn("ERROR stderr erro parcial concluido", content)
        self.assertIn("CRITICAL executor Exceção não tratada", content)
        self.assertIn("ValueError: falha simulada", content)

    def test_thread_exceptions_are_logged(self):
        self.handler = runtime.configure_file_logging(self.path)

        def boom():
            raise RuntimeError("thread falhou")

        thread = threading.Thread(target=boom, name="heartbeat-teste")
        thread.start()
        thread.join()
        content = self.read()
        self.assertIn("heartbeat-teste", content)
        self.assertIn("RuntimeError: thread falhou", content)

    def test_file_rotates_within_limit(self):
        with mock.patch.object(runtime, "LOG_MAX_BYTES", 2000), \
                mock.patch.object(runtime, "LOG_BACKUP_COUNT", 2):
            self.handler = runtime.configure_file_logging(self.path)
        for index in range(200):
            logging.getLogger("rotacao").info("linha %03d %s", index, "x" * 40)
        self.handler.flush()
        files = sorted(p.name for p in self.path.parent.iterdir())
        self.assertEqual(files, ["executor.log", "executor.log.1", "executor.log.2"])
        for name in files:
            self.assertLessEqual((self.path.parent / name).stat().st_size, 2200)


@unittest.skipUnless(sys.platform == "win32", "mutex nomeado do Windows")
class ScriptSingleInstanceTests(unittest.TestCase):
    ENV = {
        "NEXUS_LOCAL_AGENT_SERVER_URL": "https://nexus.invalid",
        "NEXUS_LOCAL_AGENT_ID": "teste-script",
        "NEXUS_LOCAL_AGENT_SSW_HANDLERS_ENABLED": "false",
        "NEXUS_SSW_REMOTE_AUTH_ENABLED": "false",
        "PYTHONIOENCODING": "utf-8",
    }

    def run_script(self, log: Path, **extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--log-file", str(log)],
            env={**os.environ, **self.ENV, **extra}, cwd=PROJECT_ROOT,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def test_second_instance_exits_3_without_touching_log_or_network(self):
        import ctypes

        handle = runtime.acquire_single_instance()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "logs" / "executor.log"
                completed = self.run_script(log, NEXUS_LOCAL_AGENT_TOKEN="t" * 40)
                self.assertFalse(log.parent.exists(), "o log não pode ser aberto antes do mutex")
        finally:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
        self.assertEqual(completed.returncode, 3, completed.stderr)
        self.assertIn("Outra instância do executor central já está ativa", completed.stderr)

    def test_first_instance_opens_log_after_mutex_and_records_config_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "executor.log"
            completed = self.run_script(log, NEXUS_LOCAL_AGENT_TOKEN="curto")
            content = log.read_text(encoding="utf-8")
        self.assertNotEqual(completed.returncode, 3)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("CRITICAL executor Exceção não tratada", content)
        self.assertIn("Token do executor fora do tamanho permitido", content)
        self.assertNotIn("t" * 40, content)


if __name__ == "__main__":
    unittest.main()
