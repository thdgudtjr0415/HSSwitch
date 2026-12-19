"""
전역 단축키(RegisterHotKey).

keyboard 라이브러리의 저수준 키보드 훅은 Windows가 응답이 늦은 훅을 조용히 떼어내면(부팅 직후, 절전 복귀 뒤 등)
앱은 살아 있는데 단축키만 안 먹는다. RegisterHotKey는 등록한 조합만 OS가 직접 전달하므로 훅이 떨어질 일이 없고,
다른 프로그램이 이미 쓰는 조합은 등록 실패로 바로 알 수 있다.
RegisterHotKey는 등록한 스레드의 메시지 큐로 WM_HOTKEY를 보내므로, 전용 스레드 하나가 등록/해제/메시지 처리를 모두 한다.
"""

import ctypes
import queue
import re
import sys
import threading
from ctypes import wintypes

import crash_log

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32")

_user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_user32.RegisterHotKey.restype = wintypes.BOOL
_user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
_user32.PeekMessageW.restype = wintypes.BOOL
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_WM_QUIT = 0x0012
_WM_HOTKEY = 0x0312
_WM_APP = 0x8000  # 다른 스레드가 보낸 등록 요청을 처리하라고 깨우는 신호
_ERROR_HOTKEY_ALREADY_REGISTERED = 1409
_MOD_NOREPEAT = 0x4000  # 키를 계속 누르고 있어도 한 번만 반응

_MODIFIERS = {"ctrl": 0x2, "control": 0x2, "alt": 0x1, "shift": 0x4, "windows": 0x8, "win": 0x8}

# 단축키 이름 -> Windows 가상 키 코드 (숫자/영문/F키는 코드 범위로 처리)
NAMED_KEYS = {
    "left": 37, "up": 38, "right": 39, "down": 40, "space": 32, "enter": 13,
    "insert": 45, "home": 36, "end": 35, "page up": 33, "page down": 34,
    "`": 192, "-": 189, "=": 187, "[": 219, "]": 221, ";": 186, "'": 222, ".": 190, "/": 191, "\\": 220,
}


def _key_code(name: str) -> int | None:
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    if re.fullmatch(r"f([1-9]|1\d|2[0-4])", name):
        return 0x6F + int(name[1:])
    return NAMED_KEYS.get(name)


def parse_hotkey(hotkey: str) -> tuple[int, int]:
    """"ctrl+alt+1"을 (조합키 값, 가상 키 코드)로 바꾼다. 형식이 틀리면 ValueError."""
    modifiers, key = 0, None
    for part in hotkey.lower().split("+"):
        part = part.strip()
        if part in _MODIFIERS:
            modifiers |= _MODIFIERS[part]
        elif key is None and _key_code(part) is not None:
            key = _key_code(part)
        else:
            raise ValueError(f"알 수 없는 단축키: {hotkey}")
    if key is None:
        raise ValueError(f"키가 없는 단축키: {hotkey}")
    return modifiers, key


class HotkeyManager:
    def __init__(self):
        self._commands = queue.Queue()
        self._callbacks = {}  # RegisterHotKey id -> 눌렀을 때 부를 함수
        self._next_id = 1
        self._thread_id = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="hotkeys", daemon=True)
        self._thread.start()
        self._ready.wait()

    def set_hotkeys(self, hotkeys: list[tuple[str, object]]) -> list[tuple[str, str]]:
        """기존 등록을 모두 풀고 (단축키, 눌렀을 때 부를 함수) 목록을 새로 등록한다.
        등록하지 못한 (단축키, 이유) 목록을 돌려준다."""
        done, failures = threading.Event(), []
        self._commands.put((hotkeys, done, failures))
        _user32.PostThreadMessageW(self._thread_id, _WM_APP, 0, 0)
        done.wait(timeout=3)
        return failures

    def stop(self):
        _user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
        self._thread.join(timeout=1)

    def _run(self):
        msg = wintypes.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # 이 스레드의 메시지 큐를 만든다
        self._thread_id = _kernel32.GetCurrentThreadId()
        self._ready.set()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == _WM_HOTKEY:
                self._fire(msg.wParam)
            elif msg.message == _WM_APP:
                while not self._commands.empty():
                    self._apply(*self._commands.get_nowait())
        self._unregister_all()

    def _fire(self, hotkey_id: int):
        callback = self._callbacks.get(hotkey_id)
        if callback is None:
            return
        try:
            callback()
        except Exception:  # 콜백 하나가 실패해도 이 스레드가 죽으면 이후 단축키가 모두 멈춘다
            crash_log.log_exception(*sys.exc_info(), "단축키 콜백")

    def _apply(self, hotkeys, done: threading.Event, failures: list):
        self._unregister_all()
        for hotkey, callback in hotkeys:
            try:
                modifiers, key = parse_hotkey(hotkey)
            except ValueError:
                failures.append((hotkey, "형식이 올바르지 않아요"))
                continue
            hotkey_id, self._next_id = self._next_id, self._next_id + 1
            if _user32.RegisterHotKey(None, hotkey_id, modifiers | _MOD_NOREPEAT, key):
                self._callbacks[hotkey_id] = callback
            else:
                error = ctypes.get_last_error()
                reason = (
                    "다른 프로그램이 이미 쓰고 있어요" if error == _ERROR_HOTKEY_ALREADY_REGISTERED
                    else f"Windows 오류 {error}"
                )
                failures.append((hotkey, reason))
        done.set()

    def _unregister_all(self):
        for hotkey_id in self._callbacks:
            _user32.UnregisterHotKey(None, hotkey_id)
        self._callbacks.clear()
