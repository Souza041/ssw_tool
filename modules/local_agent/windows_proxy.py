"""Resolve PAC through WinHTTP for the Nexus endpoint, never evaluate JS ourselves."""
import ctypes as C
from ctypes import wintypes as W
from urllib.parse import urlsplit
import os


ERROR_FILE_NOT_FOUND = 2
ERROR_WINHTTP_AUTODETECTION_FAILED = 12180
WPAD_ABSENT = object()


class IEProxyConfig(C.Structure):
    _fields_ = [('auto', W.BOOL), ('pac', C.c_void_p), ('proxy', C.c_void_p), ('bypass', C.c_void_p)]


class AutoProxyOptions(C.Structure):
    _fields_ = [('flags', W.DWORD), ('detect', W.DWORD), ('pac', W.LPCWSTR),
                ('reserved', C.c_void_p), ('reserved_flags', W.DWORD), ('auto_logon', W.BOOL)]


class ProxyInfo(C.Structure):
    _fields_ = [('access', W.DWORD), ('proxy', C.c_void_p), ('bypass', C.c_void_p)]


class ProxyResolutionError(RuntimeError):
    """A configured proxy policy could not be resolved."""


def _autoproxy_failure(error, *, autodetect, pac_url, static_proxy):
    # 12180 means WPAD could not discover a PAC URL. It is safe to use DIRECT
    # only when WPAD was the sole proxy signal for this Windows user.
    if (error == ERROR_WINHTTP_AUTODETECTION_FAILED and autodetect
            and not pac_url and not static_proxy):
        return WPAD_ABSENT
    if pac_url:
        raise ProxyResolutionError(f'PAC configurado indisponível (WinHTTP {error}).')
    if static_proxy:
        raise ProxyResolutionError(f'Proxy Windows não pôde ser resolvido (WinHTTP {error}).')
    raise ProxyResolutionError(f'Descoberta de proxy falhou (WinHTTP {error}).')


def proxy_url(value):
    value = value.strip()
    if '://' not in value:
        value = 'http://' + value
    p = urlsplit(value)
    if (p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password
            or p.path not in ('', '/') or p.query or p.fragment or any(c.isspace() for c in value)):
        raise ValueError('Proxy Nexus inválido ou não suportado.')
    _ = p.port
    return value


def select_proxy(value):
    # WinHTTP may return protocol-specific mappings. Do not silently use DIRECT
    # as a fallback when the selected proxy is unavailable.
    entries = [x.strip() for x in value.split(';') if x.strip()]
    specific = [x.split('=', 1)[1] for x in entries if x.lower().startswith('https=')]
    generic = [x for x in entries if '=' not in x]
    choices = specific or generic
    if not choices:
        raise RuntimeError('PAC sem proxy HTTPS suportado.')
    return proxy_url(choices[0])


def resolve_pac(url, *, api=None, kernel=None, last_error=None):
    """None = no automatic policy; empty string = explicit DIRECT decision."""
    if os.name != 'nt' and api is None:
        return None
    api = api or C.WinDLL('winhttp', use_last_error=True)
    kernel = kernel or C.WinDLL('kernel32', use_last_error=True)
    last_error = last_error or C.get_last_error
    kernel.GlobalFree.argtypes = [C.c_void_p]
    kernel.GlobalFree.restype = C.c_void_p
    api.WinHttpGetIEProxyConfigForCurrentUser.argtypes = [C.POINTER(IEProxyConfig)]
    api.WinHttpGetIEProxyConfigForCurrentUser.restype = W.BOOL
    api.WinHttpOpen.argtypes = [W.LPCWSTR, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD]
    api.WinHttpOpen.restype = C.c_void_p
    api.WinHttpCloseHandle.argtypes = [C.c_void_p]
    api.WinHttpGetProxyForUrl.argtypes = [C.c_void_p, W.LPCWSTR, C.POINTER(AutoProxyOptions), C.POINTER(ProxyInfo)]
    api.WinHttpGetProxyForUrl.restype = W.BOOL
    ie = IEProxyConfig()
    info = ProxyInfo()
    handle = None
    try:
        configured = api.WinHttpGetIEProxyConfigForCurrentUser(C.byref(ie))
        if not configured:
            error = last_error()
            if error == ERROR_FILE_NOT_FOUND:
                return None
            raise ProxyResolutionError(f'Não foi possível consultar o proxy Windows (WinHTTP {error}).')
        if not ie.pac and not ie.auto:
            return None
        pac = C.wstring_at(ie.pac) if ie.pac else None
        static = C.wstring_at(ie.proxy) if ie.proxy else None
        opts = AutoProxyOptions(2 if pac else 1, 0 if pac else 3, pac, None, 0, False)
        handle = api.WinHttpOpen('NexusAgent', 1, None, None, 0)
        if not handle:
            error = last_error()
            raise ProxyResolutionError(f'Não foi possível iniciar WinHTTP (WinHTTP {error}).')
        resolved = api.WinHttpGetProxyForUrl(handle, url, C.byref(opts), C.byref(info))
        if not resolved:
            error = last_error()
            return _autoproxy_failure(error, autodetect=bool(ie.auto),
                                      pac_url=pac, static_proxy=static)
        if info.access == 1:
            return ''
        if info.access != 3 or not info.proxy:
            raise RuntimeError('Resposta PAC não suportada.')
        return select_proxy(C.wstring_at(info.proxy))
    finally:
        if handle:
            api.WinHttpCloseHandle(handle)
        for ptr in (ie.pac, ie.proxy, ie.bypass, info.proxy, info.bypass):
            if ptr:
                kernel.GlobalFree(ptr)
