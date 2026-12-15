"""Antigravity CLI adapter wrapping `agy` stream-json execution and conversation resume."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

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

DEFAULT_ANTIGRAVITY_MODELS: tuple[str, ...] = (
    "gemini-4-neon-low",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-carbon-low",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-hydrogen-low",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
)

ANTIGRAVITY_CAPABILITIES = AdapterCapabilities(
    native_resume=True,
    multi_turn_streaming=True,
    structured_output=True,
    enforced_read_only=True,
    workspace_editing=True,
    cancellation=True,
    model_selection=True,
    supported_auth=(BillingMode.SUBSCRIPTION,),
)


def discover_antigravity_executable() -> Path:
    """Resolve agy.exe from PATH or %LOCALAPPDATA%\\agy\\bin\\agy.exe."""
    on_path = shutil.which("agy")
    if on_path:
        return verify_executable(on_path)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if cand.is_file():
            return verify_executable(cand)
    raise FileNotFoundError("agy executable not found on PATH or under LOCALAPPDATA")


def parse_agy_models_output(stdout: str) -> tuple[str, ...]:
    """Parse model IDs from `agy models` tab-delimited output."""
    models: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("fetching available models"):
            continue
        model_id = line.split("\t", 1)[0].strip()
        if model_id and " " not in model_id:
            models.append(model_id)
    return tuple(models)


def build_agy_session_settings(permission_scope: PermissionScope) -> dict[str, Any]:
    """Build ephemeral --settings dict enforcing no paid credits/API fallback and denials."""
    if permission_scope == PermissionScope.TEXT_ONLY:
        deny = [
            "read_file(*)",
            "write_file(*)",
            "edit_file(*)",
            "command(*)",
            "mcp(*)",
        ]
    elif permission_scope == PermissionScope.READ_ONLY:
        deny = [
            "write_file(*)",
            "edit_file(*)",
            "command(*)",
            "mcp(*)",
        ]
    else:
        deny = ["mcp(*)"]

    return {
        "useG1Credits": False,
        "modelProvider": "",
        "enableTerminalSandbox": True,
        "permissions": {"deny": deny},
    }


def classify_antigravity_error(
    stderr: str,
    error_text: str,
    *,
    finished_reason: str | None,
    exit_code: int | None,
    timed_out: bool,
    cancelled: bool,
) -> tuple[TurnOutcomeStatus, ErrorCategory]:
    """Translate Antigravity CLI failure signals into normalized status and ErrorCategory."""
    if cancelled:
        return TurnOutcomeStatus.CANCELLED, ErrorCategory.CANCELLED
    if (
        timed_out
        or exit_code == 3
        or finished_reason == "print_timeout"
        or "deadline_exceeded" in stderr.lower()
    ):
        return TurnOutcomeStatus.FAILED, ErrorCategory.TIMEOUT

    combined = f"{stderr}\n{error_text}".lower()
    if "invalid model" in combined or "not recognized as a known model" in combined:
        return TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL
    if (
        "not logged in" in combined
        or "unauthenticated" in combined
        or "unauthorized" in combined
        or "agy login" in combined
    ):
        return TurnOutcomeStatus.FAILED, ErrorCategory.AUTH
    if (
        "resource_exhausted" in combined
        or "quota" in combined
        or "rate limit" in combined
        or "limit reached" in combined
    ):
        return TurnOutcomeStatus.FAILED, ErrorCategory.QUOTA
    if "conversation" in combined and (
        "not found" in combined
        or "expired" in combined
        or "does not exist" in combined
    ):
        return TurnOutcomeStatus.SESSION_EXPIRED, ErrorCategory.SESSION_EXPIRED
    if "permission denied" in combined:
        return TurnOutcomeStatus.FAILED, ErrorCategory.PERMISSION_DENIED
    return TurnOutcomeStatus.FAILED, ErrorCategory.TRANSPORT


def _mode_for_scope(scope: PermissionScope) -> str:
    if scope == PermissionScope.WORKSPACE_WRITE:
        return "accept-edits"
    return "plan"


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


class AntigravityAdapter(AgentAdapter):
    """Adapter executing non-interactive `agy` NDJSON turns and conversation resume."""

    def __init__(
        self,
        *,
        executable: Path | str | None = None,
        base_argv: Sequence[str] | None = None,
        available_models: tuple[str, ...] = DEFAULT_ANTIGRAVITY_MODELS,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self._executable = verify_executable(executable) if executable is not None else None
        self._base_argv = list(base_argv) if base_argv is not None else None
        self._available_models = available_models
        self._extra_env = dict(extra_env) if extra_env else None
        self._cancel_events: dict[str, asyncio.Event] = {}

    @property
    def adapter_id(self) -> str:
        return "antigravity"

    @property
    def capabilities(self) -> AdapterCapabilities:
        return ANTIGRAVITY_CAPABILITIES

    def _resolve_base_argv(self) -> list[str]:
        if self._base_argv is not None:
            return list(self._base_argv)
        if self._executable is None:
            self._executable = discover_antigravity_executable()
        return [str(self._executable)]

    async def probe(self) -> ProbeResult:
        try:
            base = self._resolve_base_argv()
        except FileNotFoundError as exc:
            return ProbeResult(
                adapter_id=self.adapter_id,
                available=False,
                version="",
                capabilities=ANTIGRAVITY_CAPABILITIES,
                available_models=self._available_models,
                detail=str(exc),
            )
        ver_res, models_res = await asyncio.gather(
            run_managed_process(
                [*base, "--version"],
                cwd=os.getcwd(),
                env=build_restricted_env(self._extra_env),
                timeout_seconds=10.0,
            ),
            run_managed_process(
                [*base, "models"],
                cwd=os.getcwd(),
                env=build_restricted_env(self._extra_env),
                timeout_seconds=15.0,
            ),
        )
        parsed = parse_agy_models_output(models_res.stdout) if models_res.exit_code == 0 else ()
        if parsed:
            self._available_models = parsed
        return ProbeResult(
            adapter_id=self.adapter_id,
            available=ver_res.exit_code == 0,
            version=ver_res.stdout.strip() or ver_res.stderr.strip(),
            capabilities=ANTIGRAVITY_CAPABILITIES,
            available_models=self._available_models,
            detail=None if ver_res.exit_code == 0 else ver_res.stderr.strip(),
        )

    def validate_profile(self, profile: ModelProfile) -> None:
        if profile.billing_mode not in ANTIGRAVITY_CAPABILITIES.supported_auth:
            raise ConfigError(
                f"billing_mode {profile.billing_mode!r} is not supported by antigravity adapter"
            )
        if not profile.model:
            raise ConfigError("antigravity profile requires an explicit model")
        if self._available_models and profile.model not in self._available_models:
            raise ConfigError(
                f"unresolved model {profile.model!r} for antigravity adapter"
            )

    async def start_turn(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(ANTIGRAVITY_CAPABILITIES, request, resuming=False)
        return await self._run_turn(request, conversation_id=None, on_event=on_event)

    async def resume_session(
        self,
        request: TurnRequest,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        require_capabilities(ANTIGRAVITY_CAPABILITIES, request, resuming=True)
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
        return await self._run_turn(
            request,
            conversation_id=ref.native_session_id,
            on_event=on_event,
        )

    async def cancel(self, attempt_id: str) -> None:
        ev = self._cancel_events.get(attempt_id)
        if ev is not None:
            ev.set()

    async def close(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()

    async def _run_turn(
        self,
        request: TurnRequest,
        *,
        conversation_id: str | None,
        on_event: EventCallback | None,
    ) -> TurnResult:
        base = self._resolve_base_argv()
        settings_payload = build_agy_session_settings(request.permission_scope)
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            prefix="agy-settings-",
            delete=False,
            encoding="utf-8",
        ) as tf:
            json.dump(settings_payload, tf)
            settings_path = Path(tf.name)

        cancel_ev = asyncio.Event()
        self._cancel_events[request.attempt_id] = cancel_ev
        events: list[NormalizedEvent] = []
        conv_id = conversation_id
        final_status: str | None = None
        final_response = ""
        error_text = ""
        finished_reason: str | None = None
        usage = UsageMetrics()

        async def _on_line(raw_line: str) -> None:
            nonlocal conv_id, final_status, final_response, error_text, finished_reason, usage
            line = raw_line.strip()
            if not line:
                return
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return
            ev_name = obj.get("event", "")
            if obj.get("conversation_id"):
                conv_id = str(obj["conversation_id"])

            if ev_name == "init":
                init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else {}
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(
                        kind=EventKind.TURN_STARTED,
                        attempt_id=request.attempt_id,
                        payload={
                            "model": init_obj.get("model"),
                            "permission_mode": init_obj.get("permission_mode"),
                        },
                    ),
                )
            elif ev_name == "step_update":
                su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
                if su.get("conversation_id"):
                    conv_id = str(su["conversation_id"])
                if su.get("step_type") == "tool" and su.get("state") == "ERROR":
                    tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    err_obj = (
                        tool_info.get("error") if isinstance(tool_info.get("error"), dict) else {}
                    )
                    err_msg = str(err_obj.get("message", ""))
                    if "permission" in err_msg.lower():
                        await _emit(
                            events,
                            on_event,
                            NormalizedEvent(
                                kind=EventKind.TOOL_DENIED,
                                attempt_id=request.attempt_id,
                                message=err_msg[:300],
                            ),
                        )
            elif ev_name == "result":
                res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
                if res.get("conversation_id"):
                    conv_id = str(res["conversation_id"])
                final_status = str(res.get("status", "")) or None
                final_response = str(res.get("response", "")).strip()
                if res.get("error"):
                    error_text = str(res["error"])
                if res.get("finished_reason"):
                    finished_reason = str(res["finished_reason"])
                raw_usage = res.get("usage")
                if isinstance(raw_usage, dict):
                    usage = UsageMetrics(
                        input_tokens=raw_usage.get("input_tokens"),
                        output_tokens=raw_usage.get("output_tokens"),
                        thinking_tokens=raw_usage.get("thinking_tokens"),
                        cache_read_tokens=raw_usage.get("cache_read_tokens"),
                        total_tokens=raw_usage.get("total_tokens"),
                    )
                if final_status == "SUCCESS" and final_response:
                    await _emit(
                        events,
                        on_event,
                        NormalizedEvent(
                            kind=EventKind.MESSAGE_DELTA,
                            attempt_id=request.attempt_id,
                            message=final_response,
                        ),
                    )

        try:
            argv = [
                *base,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--mode",
                _mode_for_scope(request.permission_scope),
                "--sandbox",
                "--model",
                str(request.profile.model),
                "--print-timeout",
                f"{int(request.deadline_seconds)}s",
                "--settings",
                str(settings_path),
            ]
            if conversation_id:
                argv.extend(["--conversation", conversation_id])

            stdin_envelope = (
                json.dumps(
                    {
                        "event": "user",
                        "message": {"content": request.prompt},
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            proc_res = await run_managed_process(
                argv,
                cwd=request.workspace_root,
                stdin_text=stdin_envelope,
                env=build_restricted_env(self._extra_env),
                timeout_seconds=float(request.deadline_seconds) + 5.0,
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
                    native_session_id=conv_id,
                )
                if conv_id
                else request.session_ref
            )

            if (
                not proc_res.cancelled
                and not proc_res.timed_out
                and proc_res.exit_code == 0
                and final_status == "SUCCESS"
                and final_response
                and out_ref is not None
            ):
                await _emit(
                    events,
                    on_event,
                    NormalizedEvent(kind=EventKind.TURN_COMPLETED, attempt_id=request.attempt_id),
                )
                return TurnResult(
                    status=TurnOutcomeStatus.COMPLETED,
                    answer=final_response,
                    session_ref=out_ref,
                    usage=usage,
                    events=events,
                )

            status, category = classify_antigravity_error(
                proc_res.stderr,
                error_text,
                finished_reason=finished_reason,
                exit_code=proc_res.exit_code,
                timed_out=proc_res.timed_out,
                cancelled=proc_res.cancelled,
            )
            err_msg = (
                error_text
                or proc_res.stderr.strip()[:500]
                or f"agy exited with code {proc_res.exit_code} without SUCCESS result"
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
                answer=final_response,
                session_ref=out_ref,
                usage=usage,
                error_category=category,
                error_message=err_msg,
                events=events,
            )
        finally:
            self._cancel_events.pop(request.attempt_id, None)
            settings_path.unlink(missing_ok=True)
