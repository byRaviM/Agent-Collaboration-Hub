"""Codex CLI adapter wrapping `codex exec` JSONL execution and session resumption."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from hub.adapters.base import (
    AgentAdapter,
    CapabilityError,
    EventCallback,
    require_capabilities,
)
from hub.adapters.process import (
    build_restricted_env,
    run_managed_process,
    verify_executable,
)
from hub.config import ConfigError
from hub.contracts import (
    AdapterCapabilities,
    BillingMode,
    ErrorCategory,
    EventKind,
    ModelProfile,
    NormalizedEvent,
    PermissionScope,
    ProbeResult,
    ProviderSessionRef,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
    UsageMetrics,
)

DEFAULT_CODEX_MODELS: tuple[str, ...] = (
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-luna",
)

CODEX_CAPABILITIES = AdapterCapabilities(
    native_resume=True,
    multi_turn_streaming=True,
    structured_output=True,
    enforced_read_only=True,
    workspace_editing=True,
    cancellation=True,
    model_selection=True,
    supported_auth=(BillingMode.SUBSCRIPTION,),
)


def discover_codex_executable() -> Path:
    """Resolve codex.exe dynamically from PATH or the Windows Store Codex package."""
    on_path = shutil.which("codex")
    if on_path:
        return verify_executable(on_path)

    ps_cmd = (
        "$p = Get-AppxPackage -Name '*Codex*' -ErrorAction SilentlyContinue "
        "| Select-Object -First 1; "
        "if ($p) { Join-Path $p.InstallLocation 'app\\resources\\codex.exe' }"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=10,
    )
    candidate = res.stdout.strip()
    if candidate:
        return verify_executable(candidate)
    raise FileNotFoundError("codex executable not found on PATH or in OpenAI.Codex package")


def classify_codex_error(
    stderr: str,
    error_messages: Sequence[str],
    *,
    timed_out: bool,
    cancelled: bool,
) -> tuple[TurnOutcomeStatus, ErrorCategory]:
    """Translate Codex CLI failure signals into normalized status and ErrorCategory."""
    if cancelled:
        return TurnOutcomeStatus.CANCELLED, ErrorCategory.CANCELLED
    if timed_out:
        return TurnOutcomeStatus.FAILED, ErrorCategory.TIMEOUT

    combined = "\n".join([stderr, *error_messages]).lower()
    if "not logged in" in combined or "unauthorized" in combined or "authentication" in combined:
        return TurnOutcomeStatus.FAILED, ErrorCategory.AUTH
    if (
        "not supported when using codex" in combined
        or "invalid model" in combined
        or "unknown model" in combined
    ):
        return TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL
    if (
        "quota" in combined
        or "usage limit" in combined
        or "rate limit" in combined
        or "insufficient credits" in combined
    ):
        return TurnOutcomeStatus.FAILED, ErrorCategory.QUOTA
    if (
        "session" in combined
        or "thread" in combined
    ) and (
        "not found" in combined
        or "expired" in combined
        or "no such" in combined
    ):
        return TurnOutcomeStatus.SESSION_EXPIRED, ErrorCategory.SESSION_EXPIRED
    if "permission denied" in combined or 'rejected("approval request failed")' in combined:
        return TurnOutcomeStatus.FAILED, ErrorCategory.PERMISSION_DENIED
    return TurnOutcomeStatus.FAILED, ErrorCategory.TRANSPORT


def _sandbox_flag_for_scope(scope: PermissionScope) -> str:
    if scope == PermissionScope.WORKSPACE_WRITE:
        return "workspace-write"
    return "read-only"


async def _emit(
    events: list[NormalizedEvent],
    on_event: EventCallback | None,
    event: NormalizedEvent,
) -> None:
    events.append(event)
    if on_event is not None:
        maybe = on_event(event)
        if maybe is not None:
            await maybe


class CodexAdapter(AgentAdapter):
    """Adapter executing non-interactive `codex exec` and `codex exec resume` turns."""

    def __init__(
        self,
        *,
        executable: Path | str | None = None,
        base_argv: Sequence[str] | None = None,
        available_models: tuple[str, ...] = DEFAULT_CODEX_MODELS,
        allowed_efforts: tuple[str, ...] = ("low", "medium", "high", "xhigh"),
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self._executable = verify_executable(executable) if executable is not None else None
        self._base_argv = list(base_argv) if base_argv is not None else None
        self._available_models = available_models
        self._allowed_efforts = allowed_efforts
        self._extra_env = dict(extra_env) if extra_env else None
        self._cancel_events: dict[str, asyncio.Event] = {}

    @property
    def adapter_id(self) -> str:
        return "codex"

    @property
    def capabilities(self) -> AdapterCapabilities:
        return CODEX_CAPABILITIES

    def _resolve_base_argv(self) -> list[str]:
        if self._base_argv is not None:
            return list(self._base_argv)
        if self._executable is None:
            self._executable = discover_codex_executable()
        return [str(self._executable)]

    async def probe(self) -> ProbeResult:
        try:
            base = self._resolve_base_argv()
        except FileNotFoundError as exc:
            return ProbeResult(
                adapter_id=self.adapter_id,
                available=False,
                version="",
                capabilities=CODEX_CAPABILITIES,
                available_models=self._available_models,
                detail=str(exc),
            )
        res = await run_managed_process(
            [*base, "--version"],
            cwd=os.getcwd(),
            env=build_restricted_env(self._extra_env),
            timeout_seconds=10.0,
        )
        version = res.stdout.strip() or res.stderr.strip()
        return ProbeResult(
            adapter_id=self.adapter_id,
            available=res.exit_code == 0,
            version=version,
            capabilities=CODEX_CAPABILITIES,
            available_models=self._available_models,
            detail=None if res.exit_code == 0 else res.stderr.strip(),
        )

    def validate_profile(self, profile: ModelProfile) -> None:
        if profile.billing_mode not in CODEX_CAPABILITIES.supported_auth:
            raise ConfigError(
                f"billing_mode {profile.billing_mode!r} is not supported by codex adapter"
            )
        if not profile.model:
            raise ConfigError("codex profile requires an explicit model")
        if self._available_models and profile.model not in self._available_models:
            raise ConfigError(
                f"unresolved model {profile.model!r} for codex adapter"
            )
        if profile.reasoning_effort is not None and (
            profile.reasoning_effort not in self._allowed_efforts
        ):
            raise ConfigError(f"unsupported reasoning_effort {profile.reasoning_effort!r}")

    async def start_turn(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(CODEX_CAPABILITIES, request, resuming=False)
        base = self._resolve_base_argv()
        sandbox = _sandbox_flag_for_scope(request.permission_scope)
        argv = [
            *base,
            "exec",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            sandbox,
            "--model",
            str(request.profile.model),
        ]
        if request.profile.reasoning_effort:
            argv.extend(["-c", f'model_reasoning_effort="{request.profile.reasoning_effort}"'])
        argv.extend(["--json", "-"])
        return await self._run_turn(argv, request, on_event=on_event)

    async def resume_session(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(CODEX_CAPABILITIES, request, resuming=True)
        if request.session_ref is None:
            raise CapabilityError("resume_session requires an explicit session_ref")
        ref = request.session_ref
        if (
            ref.adapter_id != self.adapter_id
            or ref.project_id != request.project_id
            or ref.profile_id != request.profile.profile_id
            or ref.workspace_root != request.workspace_root
            or ref.permission_scope != request.permission_scope
        ):
            raise CapabilityError("session_ref scope does not match turn request scope")

        base = self._resolve_base_argv()
        sandbox = _sandbox_flag_for_scope(request.permission_scope)
        argv = [
            *base,
            "exec",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            sandbox,
            "resume",
            "--model",
            str(request.profile.model),
        ]
        if request.profile.reasoning_effort:
            argv.extend(["-c", f'model_reasoning_effort="{request.profile.reasoning_effort}"'])
        argv.extend(["--json", ref.native_session_id, "-"])
        return await self._run_turn(argv, request, on_event=on_event)

    async def cancel(self, attempt_id: str) -> None:
        ev = self._cancel_events.get(attempt_id)
        if ev is not None:
            ev.set()

    async def close(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()

    async def _run_turn(
        self,
        argv: list[str],
        request: TurnRequest,
        *,
        on_event: EventCallback | None,
    ) -> TurnResult:
        cancel_ev = asyncio.Event()
        self._cancel_events[request.attempt_id] = cancel_ev
        events: list[NormalizedEvent] = []
        thread_id = request.session_ref.native_session_id if request.session_ref else None
        agent_messages: list[str] = []
        error_messages: list[str] = []
        turn_completed = False
        usage = UsageMetrics()

        async def _on_line(raw_line: str) -> None:
            nonlocal thread_id, turn_completed, usage
            line = raw_line.strip()
            if not line:
                return
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return
            etype = obj.get("type", "")
            if etype == "thread.started":
                if obj.get("thread_id"):
                    thread_id = str(obj["thread_id"])
            elif etype == "turn.started":
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(kind=EventKind.TURN_STARTED, attempt_id=request.attempt_id),
                )
            elif etype == "item.completed":
                item = obj.get("item")
                if isinstance(item, dict):
                    itype = item.get("type")
                    if itype == "agent_message":
                        text = str(item.get("text", ""))
                        if text:
                            agent_messages.append(text)
                            await _emit(
                                events,
                                on_event,
                                NormalizedEvent(
                                    kind=EventKind.MESSAGE_DELTA,
                                    attempt_id=request.attempt_id,
                                    message=text,
                                ),
                            )
                    elif itype == "command_execution" and item.get("status") == "failed":
                        await _emit(
                            events,
                            on_event,
                            NormalizedEvent(
                                kind=EventKind.TOOL_DENIED,
                                attempt_id=request.attempt_id,
                                message="command execution rejected",
                            ),
                        )
                    elif itype == "error":
                        msg = str(item.get("message", ""))
                        if msg:
                            error_messages.append(msg)
            elif etype == "error":
                msg = str(obj.get("message", ""))
                if msg:
                    error_messages.append(msg)
            elif etype == "turn.failed":
                err = obj.get("error")
                if isinstance(err, dict) and err.get("message"):
                    error_messages.append(str(err["message"]))
            elif etype == "turn.completed":
                turn_completed = True
                raw_usage = obj.get("usage")
                if isinstance(raw_usage, dict):
                    usage = UsageMetrics(
                        input_tokens=raw_usage.get("input_tokens"),
                        output_tokens=raw_usage.get("output_tokens"),
                        thinking_tokens=raw_usage.get("thinking_tokens"),
                        cache_read_tokens=raw_usage.get("cached_input_tokens"),
                        total_tokens=raw_usage.get("total_tokens"),
                    )

        try:
            proc_res = await run_managed_process(
                argv,
                cwd=request.workspace_root,
                stdin_text=request.prompt,
                env=build_restricted_env(self._extra_env),
                timeout_seconds=float(request.deadline_seconds),
                cancel_event=cancel_ev,
                on_stdout_line=_on_line,
            )

            out_ref = (
                ProviderSessionRef(
                    adapter_id=self.adapter_id,
                    profile_id=request.profile.profile_id,
                    project_id=request.project_id,
                    workspace_root=request.workspace_root,
                    permission_scope=request.permission_scope,
                    native_session_id=thread_id,
                )
                if thread_id
                else request.session_ref
            )

            answer = "\n".join(agent_messages).strip()
            if (
                not proc_res.cancelled
                and not proc_res.timed_out
                and proc_res.exit_code == 0
                and turn_completed
                and answer
                and out_ref is not None
            ):
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(kind=EventKind.TURN_COMPLETED, attempt_id=request.attempt_id),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.COMPLETED,
                    answer=answer,
                    session_ref=out_ref,
                    usage=usage,
                    events=events,
                )

            status, category = classify_codex_error(
                proc_res.stderr,
                error_messages,
                timed_out=proc_res.timed_out,
                cancelled=proc_res.cancelled,
            )
            err_msg = (
                error_messages[-1]
                if error_messages
                else (
                    proc_res.stderr.strip()[:500]
                    or f"codex exited with code {proc_res.exit_code} without completed response"
                )
            )
            end_kind = (
                EventKind.TURN_CANCELLED
                if status == TurnOutcomeStatus.CANCELLED
                else EventKind.TURN_FAILED
            )
            await _emit(
                events,
                on_event,
                NormalizedEvent(kind=end_kind, attempt_id=request.attempt_id, message=err_msg),
            )
            return TurnResult(
                status=status,
                answer=answer,
                session_ref=out_ref,
                usage=usage,
                error_category=category,
                error_message=err_msg,
                events=events,
            )
        finally:
            self._cancel_events.pop(request.attempt_id, None)
