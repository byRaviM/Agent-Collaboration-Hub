"""Windows named-pipe IPC and single-instance locking with current-user DACL."""

from __future__ import annotations

import ctypes
import hashlib
import json
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_ALWAYS = 4
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080

PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255

ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_PIPE_BUSY = 231
ERROR_FILE_NOT_FOUND = 2
ERROR_SHARING_VIOLATION = 32

TOKEN_QUERY = 0x0008
TokenUser = 1
SDDL_REVISION_1 = 1
MAX_MESSAGE_BYTES = 4 * 1024 * 1024


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


# Explicit 64-bit Win32 signatures so HANDLE and pointer values never truncate.
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(SECURITY_ATTRIBUTES),
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CreateNamedPipeW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(SECURITY_ATTRIBUTES),
]
kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
kernel32.ConnectNamedPipe.restype = wintypes.BOOL
kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
kernel32.WaitNamedPipeW.restype = wintypes.BOOL
kernel32.ReadFile.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
kernel32.ReadFile.restype = wintypes.BOOL
kernel32.WriteFile.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
kernel32.WriteFile.restype = wintypes.BOOL

advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.ConvertSidToStringSidW.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.LPWSTR),
]
advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(wintypes.ULONG),
]
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL


class TransportError(RuntimeError):
    """Raised on named-pipe or instance-lock transport errors."""


def current_user_sid_string() -> str:
    """Return the SDDL SID string for the current signed-in Windows user."""
    token = wintypes.HANDLE()
    proc = kernel32.GetCurrentProcess()
    if not advapi32.OpenProcessToken(proc, TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, TokenUser, buf, needed.value, ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
        sid_str_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(user.User.Sid, ctypes.byref(sid_str_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(sid_str_ptr.value)
        finally:
            kernel32.LocalFree(ctypes.cast(sid_str_ptr, ctypes.c_void_p))
    finally:
        kernel32.CloseHandle(token)


def _create_user_only_security_attributes() -> tuple[SECURITY_ATTRIBUTES, ctypes.c_void_p]:
    sid = current_user_sid_string()
    sddl = f"D:P(A;;GA;;;{sid})"
    sd = ctypes.c_void_p()
    sd_size = wintypes.ULONG(0)
    ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        SDDL_REVISION_1,
        ctypes.byref(sd),
        ctypes.byref(sd_size),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    sa = SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = sd.value
    sa.bInheritHandle = False
    return sa, sd


def pipe_name_for_state_dir(state_dir: Path | str) -> str:
    """Compute a deterministic Windows named pipe path for a hub state directory."""
    digest = hashlib.sha256(str(Path(state_dir).resolve()).lower().encode("utf-8")).hexdigest()[:16]
    return rf"\\.\pipe\agent-hub-{digest}"


class InstanceLock:
    """Exclusive OS-level lock file ensuring one service owns a state directory."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._handle: int | None = None

    def try_acquire(self) -> bool:
        """Attempt non-blocking acquisition of the single-instance lock."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        sa, sd = _create_user_only_security_attributes()
        try:
            handle = kernel32.CreateFileW(
                str(self._lock_path),
                GENERIC_READ | GENERIC_WRITE,
                0,  # exclusive: dwShareMode = 0
                ctypes.byref(sa),
                OPEN_ALWAYS,
                FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                if err == ERROR_SHARING_VIOLATION:
                    return False
                raise ctypes.WinError(err)
            self._handle = handle
            return True
        finally:
            if sd:
                kernel32.LocalFree(sd)

    def release(self) -> None:
        """Release the OS lock handle."""
        if self._handle is not None:
            kernel32.CloseHandle(self._handle)
            self._handle = None


def _read_line_from_handle(handle: int) -> bytes | None:
    buf = bytearray()
    chunk = ctypes.create_string_buffer(4096)
    bytes_read = wintypes.DWORD(0)
    while len(buf) < MAX_MESSAGE_BYTES:
        ok = kernel32.ReadFile(handle, chunk, 4096, ctypes.byref(bytes_read), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                return bytes(buf) if buf else None
            raise TransportError(f"pipe read failed with Win32 error {err}")
        if bytes_read.value == 0:
            return bytes(buf) if buf else None
        data = chunk.raw[: bytes_read.value]
        nl = data.find(b"\n")
        if nl != -1:
            buf.extend(data[:nl])
            return bytes(buf)
        buf.extend(data)
    raise TransportError("named-pipe message exceeded max size")


def _write_line_to_handle(handle: int, payload: bytes) -> None:
    data = payload + b"\n"
    written = wintypes.DWORD(0)
    total = 0
    while total < len(data):
        view = data[total:]
        c_buf = ctypes.create_string_buffer(view, len(view))
        ok = kernel32.WriteFile(handle, c_buf, len(view), ctypes.byref(written), None)
        if not ok:
            err = ctypes.get_last_error()
            raise TransportError(f"pipe write failed with Win32 error {err}")
        total += written.value


class NamedPipeServer:
    """Multi-client Windows named-pipe JSON-RPC server restricted to current user."""

    def __init__(
        self,
        pipe_name: str,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        self._pipe_name = pipe_name
        self._handler = handler
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._sa, self._sd = _create_user_only_security_attributes()
        self._accept_thread: threading.Thread | None = None
        self._client_threads: set[threading.Thread] = set()
        self._threads_lock = threading.Lock()

    @property
    def pipe_name(self) -> str:
        return self._pipe_name

    def _create_pipe_instance(self) -> int:
        handle = kernel32.CreateNamedPipeW(
            self._pipe_name,
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES,
            65536,
            65536,
            5000,
            ctypes.byref(self._sa),
        )
        if handle == INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def start(self) -> None:
        """Start accepting named-pipe clients in a background thread."""
        if self._accept_thread is not None:
            return
        self._accept_thread = threading.Thread(
            target=self._serve_loop,
            name=f"pipe-server-{self._pipe_name}",
            daemon=True,
        )
        self._accept_thread.start()
        self._ready_event.wait(timeout=5.0)

    def _serve_loop(self) -> None:
        first = True
        while not self._stop_event.is_set():
            try:
                pipe_handle = self._create_pipe_instance()
            except OSError:
                self._ready_event.set()
                break
            if first:
                self._ready_event.set()
                first = False

            connected = kernel32.ConnectNamedPipe(pipe_handle, None)
            err = ctypes.get_last_error() if not connected else 0
            if not connected and err != ERROR_PIPE_CONNECTED:
                kernel32.CloseHandle(pipe_handle)
                continue

            if self._stop_event.is_set():
                kernel32.DisconnectNamedPipe(pipe_handle)
                kernel32.CloseHandle(pipe_handle)
                break

            t = threading.Thread(
                target=self._handle_client,
                args=(pipe_handle,),
                daemon=True,
            )
            with self._threads_lock:
                self._client_threads.add(t)
            t.start()

    def _handle_client(self, pipe_handle: int) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    raw = _read_line_from_handle(pipe_handle)
                except TransportError:
                    break
                if raw is None:
                    break
                if not raw.strip():
                    continue
                try:
                    req = json.loads(raw.decode("utf-8"))
                    if not isinstance(req, dict):
                        resp: dict[str, Any] = {
                            "ok": False,
                            "error": {
                                "code": "bad_request",
                                "message": "request must be JSON object",
                            },
                        }
                    else:
                        resp = self._handler(req)
                except Exception as exc:
                    resp = {
                        "ok": False,
                        "error": {"code": "internal_error", "message": str(exc)},
                    }
                try:
                    _write_line_to_handle(
                        pipe_handle,
                        json.dumps(resp, separators=(",", ":")).encode("utf-8"),
                    )
                except TransportError:
                    break
        finally:
            kernel32.DisconnectNamedPipe(pipe_handle)
            kernel32.CloseHandle(pipe_handle)
            with self._threads_lock:
                self._client_threads.discard(threading.current_thread())

    def stop(self) -> None:
        """Stop accepting connections, wake the accept loop, and free security descriptor."""
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        # Wake blocked ConnectNamedPipe with a dummy client connect
        wake = kernel32.CreateFileW(
            self._pipe_name,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if wake != INVALID_HANDLE_VALUE:
            kernel32.CloseHandle(wake)

        if self._accept_thread is not None:
            self._accept_thread.join(timeout=3.0)
            self._accept_thread = None

        with self._threads_lock:
            threads = list(self._client_threads)
        for t in threads:
            t.join(timeout=1.0)

        if self._sd:
            kernel32.LocalFree(self._sd)
            self._sd = ctypes.c_void_p()


class NamedPipeClient:
    """Synchronous Windows named-pipe JSON-RPC client."""

    def __init__(self, pipe_name: str, *, connect_timeout: float = 5.0) -> None:
        self._pipe_name = pipe_name
        self._lock = threading.Lock()
        self._handle = self._connect(pipe_name, connect_timeout)

    @staticmethod
    def _connect(pipe_name: str, timeout: float) -> int:
        deadline = time.monotonic() + timeout
        while True:
            handle = kernel32.CreateFileW(
                pipe_name,
                GENERIC_READ | GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle != INVALID_HANDLE_VALUE:
                return handle
            err = ctypes.get_last_error()
            if time.monotonic() >= deadline:
                raise TransportError(
                    f"unable to connect to pipe {pipe_name!r} (Win32 error {err})"
                )
            if err == ERROR_PIPE_BUSY:
                kernel32.WaitNamedPipeW(pipe_name, 200)
            elif err == ERROR_FILE_NOT_FOUND:
                time.sleep(0.05)
            else:
                raise TransportError(f"pipe connect failed with Win32 error {err}")

    def __enter__(self) -> NamedPipeClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def call(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send one JSON-line request and return the parsed JSON response."""
        with self._lock:
            if self._handle is None:
                raise TransportError("pipe client is closed")
            payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
            _write_line_to_handle(self._handle, payload)
            raw = _read_line_from_handle(self._handle)
            if raw is None:
                raise TransportError("pipe closed by server before response")
            return json.loads(raw.decode("utf-8"))

    def close(self) -> None:
        """Close the named-pipe client handle."""
        with self._lock:
            if self._handle is not None:
                kernel32.CloseHandle(self._handle)
                self._handle = None
