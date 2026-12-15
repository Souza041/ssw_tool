"""Configuração por usuário e token protegido com Windows DPAPI."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
from io import StringIO
import os
from pathlib import Path
import tempfile
from typing import Any
from dotenv.parser import parse_stream


PROXY_SECRET_KEYS = frozenset({"PROXY_USER", "PROXY_PASS"})
DEFAULT_PROXY_SERVER = "http://192.168.1.1:3128"
_GENERIC_CREDENTIAL = 1
_PERSIST_CURRENT_USER_ON_COMPUTER = 2
_ERROR_NOT_FOUND = 1168


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def _credential_api():
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_Credential)),
    )
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = (ctypes.POINTER(_Credential), wintypes.DWORD)
    api.CredWriteW.restype = wintypes.BOOL
    api.CredFree.argtypes = (ctypes.c_void_p,)
    api.CredFree.restype = None
    return api


def _proxy_target(server: str) -> str:
    from ssw.browser_transport import _validated_playwright_proxy

    proxy = _validated_playwright_proxy(server, "", "")
    return "Rodobras/NexusLocalAgent/Proxy/" + proxy["server"]


def read_proxy_credentials(server: str) -> tuple[str, str] | None:
    if os.name != "nt":
        raise RuntimeError("Gerenciador de Credenciais disponível somente no Windows.")
    target = _proxy_target(server)
    api = _credential_api()
    result = ctypes.POINTER(_Credential)()
    if not api.CredReadW(target, _GENERIC_CREDENTIAL, 0, ctypes.byref(result)):
        if ctypes.get_last_error() == _ERROR_NOT_FOUND:
            return None
        raise RuntimeError("Não foi possível acessar o Gerenciador de Credenciais.")
    try:
        entry = result.contents
        password = ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize).decode("utf-8")
        username = entry.UserName or ""
        if not username or not password:
            return None
        return username, password
    finally:
        api.CredFree(result)


def save_proxy_credentials(server: str, username: str, password: str) -> None:
    from ssw.browser_transport import _validated_playwright_proxy

    if os.name != "nt":
        raise RuntimeError("Gerenciador de Credenciais disponível somente no Windows.")
    if not username.strip() or not password:
        raise ValueError("Informe usuário e senha do proxy.")
    proxy = _validated_playwright_proxy(server, username, password)
    encoded = password.encode("utf-8")
    if len(encoded) > 2560 or "\0" in username or "\0" in password:
        raise ValueError("Credenciais do proxy inválidas.")
    buffer = ctypes.create_string_buffer(encoded)
    entry = _Credential(
        Type=_GENERIC_CREDENTIAL, TargetName=_proxy_target(server), UserName=proxy["username"],
        Persist=_PERSIST_CURRENT_USER_ON_COMPUTER, CredentialBlobSize=len(encoded),
        CredentialBlob=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)),
    )
    try:
        if not _credential_api().CredWriteW(ctypes.byref(entry), 0):
            raise RuntimeError("Não foi possível salvar no Gerenciador de Credenciais.")
    finally:
        ctypes.memset(buffer, 0, len(buffer))


def migrate_proxy_credentials(path: Path, server: str) -> None:
    if not path.is_file():
        return
    raw = path.read_bytes()
    bom = b"\xef\xbb\xbf"
    bindings = list(parse_stream(StringIO(raw.decode("utf-8-sig"))))
    legacy = {binding.key: binding.value for binding in bindings if binding.key in PROXY_SECRET_KEYS}
    if not legacy:
        return
    if any(binding.error for binding in bindings):
        raise ValueError("Não foi possível migrar as credenciais do arquivo privado.")
    stored = read_proxy_credentials(server)
    if stored is None:
        username = (legacy.get("PROXY_USER") or "").strip()
        password = legacy.get("PROXY_PASS") or ""
        if not username or not password:
            return
        save_proxy_credentials(server, username, password)
        if read_proxy_credentials(server) != (username, password):
            raise RuntimeError("O armazenamento das credenciais do proxy não pôde ser confirmado.")
    cleaned = "".join(binding.original.string for binding in bindings if binding.key not in PROXY_SECRET_KEYS)
    descriptor, temporary = tempfile.mkstemp(prefix=".runtime-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((bom if raw.startswith(bom) else b"") + cleaned.encode("utf-8"))
        if path.read_bytes() != raw:
            raise RuntimeError("O arquivo privado foi alterado durante a migração.")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes) -> tuple[_Blob, Any]:
    buffer = ctypes.create_string_buffer(data)
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def protect_token(token: str) -> str:
    if os.name != "nt":
        raise RuntimeError("DPAPI está disponível somente no Windows.")
    source, keepalive = _blob(token.encode("utf-8"))
    target = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(source), "Nexus Local Agent", None, None, None, 0, ctypes.byref(target)
    ):
        raise ctypes.WinError()
    try:
        encrypted = ctypes.string_at(target.pbData, target.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)
        _ = keepalive


def unprotect_token(value: str) -> str:
    if os.name != "nt":
        raise RuntimeError("DPAPI está disponível somente no Windows.")
    source, keepalive = _blob(base64.b64decode(value, validate=True))
    target = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.pbData, target.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)
        _ = keepalive


def default_config_path() -> Path:
    root = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return root / "Nexus" / "Agent" / "config.json"


def save_config(path: Path, values: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            json.dump(values, stream, ensure_ascii=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_config(path: Path) -> dict[str, Any]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Configuração local inválida.")
    required = {"server_url", "agent_id", "token_dpapi", "tasks"}
    optional = {"identity", "expires_at", "registration_pending"}
    if (not required <= set(raw) or not set(raw) <= required | optional
            or not isinstance(raw["tasks"], list)
            or ("identity" in raw and not isinstance(raw["identity"], str))
            or ("expires_at" in raw and not isinstance(raw["expires_at"], str))
            or ("registration_pending" in raw and type(raw["registration_pending"]) is not bool)):
        raise ValueError("Configuração local incompleta.")
    return raw
