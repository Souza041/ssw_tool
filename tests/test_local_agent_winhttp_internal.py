import ctypes as C
from types import SimpleNamespace

import pytest

from modules.local_agent import windows_proxy


class Function:
    def __init__(self, callback):
        self.callback = callback

    def __call__(self, *args):
        return self.callback(*args)


def simulated_winhttp(*, auto=True, pac=None, static=None, bypass=None,
                      result="proxy", error=12180, open_error=None):
    buffers = []
    state = {"error": 0, "freed": False, "closed": False, "opened": False, "resolved": False}

    def pointer(value):
        if value is None:
            return None
        buffer = C.create_unicode_buffer(value)
        buffers.append(buffer)
        return C.cast(buffer, C.c_void_p).value

    def config(out):
        ie = C.cast(out, C.POINTER(windows_proxy.IEProxyConfig)).contents
        ie.auto = auto
        ie.pac = pointer(pac)
        ie.proxy = pointer(static)
        ie.bypass = pointer(bypass)
        return True

    def open_session(*_):
        state["opened"] = True
        if open_error is not None:
            state["error"] = open_error
            return 0
        return 123

    def resolve(_handle, _url, options, out):
        state["resolved"] = True
        options = C.cast(options, C.POINTER(windows_proxy.AutoProxyOptions)).contents
        assert options.flags == (2 if pac else 1)
        if result == "error":
            state["error"] = error
            return False
        info = C.cast(out, C.POINTER(windows_proxy.ProxyInfo)).contents
        info.access = 1 if result == "direct" else 3
        info.proxy = pointer("https=proxy.example:3128") if result == "proxy" else None
        info.bypass = pointer("*.internal")
        return True

    def free(_):
        state["freed"] = True

    api = SimpleNamespace(WinHttpGetIEProxyConfigForCurrentUser=Function(config),
                          WinHttpOpen=Function(open_session),
                          WinHttpCloseHandle=Function(lambda _: state.__setitem__("closed", True)),
                          WinHttpGetProxyForUrl=Function(resolve))
    kernel = SimpleNamespace(GlobalFree=Function(free))

    def last_error():
        assert not state["freed"] and not state["closed"], "Last error must be captured before resource cleanup"
        return state["error"]

    return api, kernel, last_error, state


def call(**kwargs):
    api, kernel, last_error, state = simulated_winhttp(**kwargs)
    return windows_proxy.resolve_pac("https://nexus.example", api=api, kernel=kernel,
                                     last_error=last_error), state


def test_wpad_absent_without_other_proxy_is_distinct_from_direct_pac():
    decision, state = call(result="error", error=12180)
    assert decision is windows_proxy.WPAD_ABSENT
    assert state["resolved"] and state["closed"]


def test_pac_proxy_and_explicit_direct():
    assert call(pac="https://pac.example/pac.js", result="proxy")[0] == "http://proxy.example:3128"
    assert call(pac="https://pac.example/pac.js", result="direct")[0] == ""


def test_static_proxy_and_bypass_skip_wpad_resolution():
    decision, state = call(auto=False, static="proxy.example:3128", bypass="*.internal")
    assert decision is None
    assert not state["opened"] and not state["resolved"]


@pytest.mark.parametrize("options", [
    {"pac": "https://pac.example/pac.js", "result": "error", "error": 12180},
    {"static": "proxy.example:3128", "result": "error", "error": 12180},
    {"result": "error", "error": 12166},
    {"open_error": 87},
])
def test_explicit_policy_and_unexpected_errors_fail_closed(options):
    with pytest.raises(windows_proxy.ProxyResolutionError, match="WinHTTP"):
        call(**options)
