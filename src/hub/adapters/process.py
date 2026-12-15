"""Managed Windows subprocess runner with restricted env, streaming UTF-8 I/O, and Job Objects."""

from __future__ import annotations

import asyncio
import codecs
import ctypes
import os
import subprocess
import time
from collections.abc import Awaitable, Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "SystemRoot",
    "ComSpec",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "PATHEXT",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
    "PATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
)

FORBIDDEN_API_KEY_ENVS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
)


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def is_pid_alive(pid: int) -> bool:
    """Return True if a Windows process ID is currently active."""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(handle)


class ProcessTreeJob:
    """Windows Job Object managing a single subprocess tree."""

    def __init__(self) -> None:
        self._handle = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            self._handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            kernel32.CloseHandle(self._handle)
            self._handle = None
            raise ctypes.WinError(err)

    def assign(self, pid: int) -> None:
        """Assign a process (and its future descendants) to this Job Object."""
        if not self._handle:
            return
        proc = kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            pid,
        )
        if not proc:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.AssignProcessToJobObject(self._handle, proc):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(proc)

    def terminate(self, exit_code: int = 137) -> None:
        """Terminate every process inside this Job Object."""
        if self._handle:
            kernel32.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        """Close the Job Object handle."""
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None


def build_restricted_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an allowlisted environment excluding provider API key variables."""
    env: dict[str, str] = {}
    for key in ALLOWED_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    for forbidden in FORBIDDEN_API_KEY_ENVS:
        env.pop(forbidden, None)
    return env


def verify_executable(path: str | Path) -> Path:
    """Verify an executable path exists and points to a file."""
    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"executable not found: {resolved}")
    return resolved


@dataclass(frozen=True, slots=True)
class ManagedProcessResult:
    """Structured outcome from running a managed subprocess."""

    exit_code: int | None
    stdout: str
    stderr: str
    stdout_lines: tuple[str, ...]
    timed_out: bool
    cancelled: bool
    elapsed_seconds: float


LineCallback = Callable[[str], Awaitable[None] | None]


async def _emit_line(cb: LineCallback | None, line: str) -> None:
    if cb is not None:
        maybe = cb(line)
        if maybe is not None:
            await maybe


async def run_managed_process(
    argv: Sequence[str],
    *,
    cwd: Path | str,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout_seconds: float = 600.0,
    cancel_event: asyncio.Event | None = None,
    on_stdout_line: LineCallback | None = None,
    max_output_bytes: int = 16 * 1024 * 1024,
) -> ManagedProcessResult:
    """Run an external CLI with restricted env, UTF-8 streaming I/O, and Job cancellation."""
    if not argv:
        raise ValueError("argv must not be empty")
    proc_env = env if env is not None else build_restricted_env()
    for forbidden in FORBIDDEN_API_KEY_ENVS:
        proc_env.pop(forbidden, None)

    t0 = time.monotonic()
    job = ProcessTreeJob()
    stdout_lines: list[str] = []
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    timed_out = False
    cancelled = False
    proc: asyncio.subprocess.Process | None = None

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=proc_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
        )
        job.assign(proc.pid)

        async def _write_stdin() -> None:
            assert proc is not None
            if proc.stdin is None:
                return
            try:
                if stdin_text is not None:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        async def _read_stdout() -> None:
            assert proc is not None
            if proc.stdout is None:
                return
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            line_buf = ""
            total_bytes = 0
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        stdout_chunks.append(tail)
                        line_buf += tail
                    if line_buf:
                        clean = line_buf.rstrip("\r")
                        stdout_lines.append(clean)
                        await _emit_line(on_stdout_line, clean)
                    break
                total_bytes += len(chunk)
                if total_bytes > max_output_bytes:
                    job.terminate(137)
                    break
                text = decoder.decode(chunk, final=False)
                if text:
                    stdout_chunks.append(text)
                    line_buf += text
                    while "\n" in line_buf:
                        raw_line, line_buf = line_buf.split("\n", 1)
                        clean = raw_line.rstrip("\r")
                        stdout_lines.append(clean)
                        await _emit_line(on_stdout_line, clean)

        async def _read_stderr() -> None:
            assert proc is not None
            if proc.stderr is None:
                return
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            total_bytes = 0
            while True:
                chunk = await proc.stderr.read(65536)
                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        stderr_chunks.append(tail)
                    break
                total_bytes += len(chunk)
                if total_bytes <= max_output_bytes:
                    text = decoder.decode(chunk, final=False)
                    if text:
                        stderr_chunks.append(text)

        stdin_task = asyncio.create_task(_write_stdin())
        stdout_task = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(_read_stderr())
        wait_task = asyncio.create_task(proc.wait())
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None

        try:
            watch: set[asyncio.Task[object]] = {wait_task}
            if cancel_task is not None:
                watch.add(cancel_task)

            done, _ = await asyncio.wait(
                watch,
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                timed_out = True
                job.terminate(137)
            elif cancel_task is not None and cancel_task in done and not wait_task.done():
                cancelled = True
                job.terminate(137)

            if not wait_task.done():
                try:
                    await asyncio.wait_for(wait_task, timeout=2.0)
                except TimeoutError:
                    job.terminate(137)

            for reader in (stdin_task, stdout_task, stderr_task):
                try:
                    await asyncio.wait_for(reader, timeout=2.0)
                except TimeoutError:
                    reader.cancel()
        finally:
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
            for t in (stdin_task, stdout_task, stderr_task, wait_task):
                if not t.done():
                    t.cancel()

        return ManagedProcessResult(
            exit_code=proc.returncode,
            stdout="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            stdout_lines=tuple(stdout_lines),
            timed_out=timed_out,
            cancelled=cancelled,
            elapsed_seconds=round(time.monotonic() - t0, 3),
        )
    finally:
        job.close()
