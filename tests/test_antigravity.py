"""Offline contract and error-translation tests for AntigravityAdapter."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from hub.adapters.antigravity import (
    AntigravityAdapter,
    build_agy_session_settings,
    classify_antigravity_error,
    parse_agy_models_output,
)
from hub.adapters.base import CapabilityError
from hub.config import ConfigError
from hub.contracts import (
    BillingMode,
    ErrorCategory,
    EventKind,
    ModelProfile,
    NormalizedEvent,
    PermissionScope,
    ProviderSessionRef,
    TurnOutcomeStatus,
    TurnRequest,
)


def _write_mock_agy(tmp_path: Path) -> Path:
    script = tmp_path / "mock_agy.py"
    script.write_text(
        """
import json, os, pathlib, sys, time

args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.30-mock")
    sys.exit(0)
if args == ["models"]:
    print("Fetching available models...")
    print("gemini-4-neon-low\\tGemini 4 Neon (Low)")
    print("gemini-4-neon-medium\\tGemini 4 Neon (Medium)")
    print("gemini-4-neon-high\\tGemini 4 Neon (High)")
    sys.exit(0)

for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
    if k in os.environ:
        sys.stderr.write(f"FORBIDDEN_ENV:{k}\\n")
        sys.exit(99)

# Verify --settings guardrails
if "--settings" not in args:
    sys.stderr.write("missing --settings\\n")
    sys.exit(97)
settings_path = pathlib.Path(args[args.index("--settings") + 1])
settings = json.loads(settings_path.read_text(encoding="utf-8"))
if settings.get("useG1Credits") is not False or settings.get("modelProvider") != "":
    sys.stderr.write("billing guard missing\\n")
    sys.exit(96)

raw_stdin = sys.stdin.read().strip()
envelope = json.loads(raw_stdin) if raw_stdin else {}
prompt = envelope.get("message", {}).get("content", "")
mode = os.environ.get("MOCK_AGY_MODE", "success")

if mode == "empty_zero":
    sys.exit(0)

if mode == "invalid_model":
    err = {
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": "invalid model selection: model nonexistent-model is not recognized",
        "finished_reason": "error",
    }
    print(json.dumps({"event": "result", "result": err}))
    sys.exit(1)

if mode == "timeout_exit3":
    err = {
        "conversation_id": "conv-timeout",
        "status": "ERROR",
        "response": "",
        "error": "print timeout after 1s with the turn still in progress",
        "finished_reason": "print_timeout",
    }
    sys.stderr.write(
        'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","reason":"print_timeout"}\\n'
    )
    print(json.dumps({"event": "result", "result": err}))
    sys.exit(3)

if mode == "auth_error":
    sys.stderr.write("Error: user is not logged in. Run agy login.\\n")
    sys.exit(1)

if mode == "quota_error":
    err = {
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": "RESOURCE_EXHAUSTED: quota limit reached",
        "finished_reason": "error",
    }
    print(json.dumps({"event": "result", "result": err}))
    sys.exit(1)

if mode == "session_lost":
    err = {
        "conversation_id": "conv-missing",
        "status": "ERROR",
        "response": "",
        "error": "conversation not found or expired",
        "finished_reason": "error",
    }
    print(json.dumps({"event": "result", "result": err}))
    sys.exit(1)

if mode == "slow":
    print(
        json.dumps({
            "event": "init",
            "conversation_id": "conv-slow",
            "init": {"model": "gemini-4-neon-low", "permission_mode": "plan"},
        }),
        flush=True,
    )
    time.sleep(20)
    sys.exit(0)

conv_id = args[args.index("--conversation") + 1] if "--conversation" in args else "conv-mock-001"
print(
    json.dumps({
        "event": "init",
        "conversation_id": conv_id,
        "init": {"model": "gemini-4-neon-low", "permission_mode": "plan"},
    })
)
if mode == "denied_write":
    print(
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "state": "ERROR",
                "step_index": 2,
                "step_type": "tool",
                "tool_name": "write_file",
                "tool_info": {
                    "error": {
                        "type": "TOOL_ERROR",
                        "message": "Permission denied for write_file(...).",
                    }
                },
            },
        })
    )
    resp = "write_file denied by permission engine"
elif mode == "large_unicode":
    resp = "ø中🚀-" + ("y" * 140000)
else:
    resp = (
        f"agy({conv_id}): {prompt} | deny={settings.get('permissions', {}).get('deny', [])}"
    )

print(
    json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "num_turns": 2 if "--conversation" in args else 1,
            "response": resp,
            "usage": {"input_tokens": 100, "output_tokens": 25, "total_tokens": 125},
        },
    })
)
sys.exit(0)
""",
        encoding="utf-8",
    )
    return script


def _profile(model: str = "gemini-4-neon-low") -> ModelProfile:
    return ModelProfile(
        profile_id="neon-low",
        adapter_id="antigravity",
        model=model,
        billing_mode=BillingMode.SUBSCRIPTION,
    )


def _request(
    tmp_path: Path,
    *,
    attempt_id: str = "att-1",
    prompt: str = "Review this ø中",
    scope: PermissionScope = PermissionScope.READ_ONLY,
    session_ref: ProviderSessionRef | None = None,
    project_id: str = "proj-1",
) -> TurnRequest:
    return TurnRequest(
        project_id=project_id,
        run_id="run-1",
        task_id="task-1",
        attempt_id=attempt_id,
        idempotency_key=f"idem-{attempt_id}",
        profile=_profile(),
        workspace_root=str(tmp_path),
        permission_scope=scope,
        prompt=prompt,
        session_ref=session_ref,
    )


def test_parse_models_and_session_settings_guardrails() -> None:
    models = parse_agy_models_output(
        "Fetching available models...\n"
        "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
        "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
    )
    assert models == ("gemini-4-neon-low", "gemini-4-neon-medium")

    ro = build_agy_session_settings(PermissionScope.READ_ONLY)
    assert ro["useG1Credits"] is False
    assert ro["modelProvider"] == ""
    assert ro["enableTerminalSandbox"] is True
    assert "write_file(*)" in ro["permissions"]["deny"]
    assert "mcp(*)" in ro["permissions"]["deny"]

    txt = build_agy_session_settings(PermissionScope.TEXT_ONLY)
    assert "read_file(*)" in txt["permissions"]["deny"]


async def test_probe_validate_start_and_resume_with_settings_cleanup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-must-not-pass")
    mock_script = _write_mock_agy(tmp_path)
    adapter = AntigravityAdapter(base_argv=[sys.executable, str(mock_script)])

    probe = await adapter.probe()
    assert probe.available is True
    assert "1.5.30-mock" in probe.version
    assert "gemini-4-neon-low" in probe.available_models

    adapter.validate_profile(_profile("gemini-4-neon-low"))
    with pytest.raises(ConfigError):
        adapter.validate_profile(_profile("unknown-model"))
    with pytest.raises(ConfigError):
        adapter.validate_profile(
            ModelProfile(
                profile_id="api",
                adapter_id="antigravity",
                model="gemini-4-neon-low",
                billing_mode=BillingMode.API,
            )
        )

    events: list[NormalizedEvent] = []

    async def on_ev(ev: NormalizedEvent) -> None:
        events.append(ev)

    res1 = await adapter.start_turn(_request(tmp_path), on_event=on_ev)
    assert res1.status == TurnOutcomeStatus.COMPLETED
    assert res1.session_ref is not None
    assert res1.session_ref.native_session_id == "conv-mock-001"
    assert res1.usage.total_tokens == 125
    assert [e.kind for e in events] == [
        EventKind.TURN_STARTED,
        EventKind.MESSAGE_DELTA,
        EventKind.TURN_COMPLETED,
    ]
    # Ensure temp settings file was cleaned up
    assert list(tmp_path.glob("agy-settings-*.json")) == []

    res2 = await adapter.resume_session(
        _request(
            tmp_path,
            attempt_id="att-2",
            prompt="Follow up",
            session_ref=res1.session_ref,
        )
    )
    assert res2.status == TurnOutcomeStatus.COMPLETED
    assert "agy(conv-mock-001): Follow up" in res2.answer

    with pytest.raises(CapabilityError):
        await adapter.resume_session(
            _request(
                tmp_path,
                attempt_id="att-bad",
                project_id="proj-other",
                session_ref=res1.session_ref,
            )
        )


async def test_handles_large_unicode_and_tool_denied_event(tmp_path: Path) -> None:
    mock_script = _write_mock_agy(tmp_path)

    ad_big = AntigravityAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_AGY_MODE": "large_unicode"},
    )
    res_big = await ad_big.start_turn(_request(tmp_path, attempt_id="att-big"))
    assert res_big.status == TurnOutcomeStatus.COMPLETED
    assert res_big.answer.startswith("ø中🚀-")
    assert len(res_big.answer) > 130000

    ad_den = AntigravityAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_AGY_MODE": "denied_write"},
    )
    res_den = await ad_den.start_turn(_request(tmp_path, attempt_id="att-den"))
    assert res_den.status == TurnOutcomeStatus.COMPLETED
    assert any(ev.kind == EventKind.TOOL_DENIED for ev in res_den.events)


@pytest.mark.parametrize(
    ("mock_mode", "expected_status", "expected_cat"),
    [
        ("empty_zero", TurnOutcomeStatus.FAILED, ErrorCategory.TRANSPORT),
        ("invalid_model", TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL),
        ("timeout_exit3", TurnOutcomeStatus.FAILED, ErrorCategory.TIMEOUT),
        ("auth_error", TurnOutcomeStatus.FAILED, ErrorCategory.AUTH),
        ("quota_error", TurnOutcomeStatus.FAILED, ErrorCategory.QUOTA),
        ("session_lost", TurnOutcomeStatus.SESSION_EXPIRED, ErrorCategory.SESSION_EXPIRED),
    ],
)
async def test_translates_antigravity_errors(
    tmp_path: Path,
    mock_mode: str,
    expected_status: TurnOutcomeStatus,
    expected_cat: ErrorCategory,
) -> None:
    mock_script = _write_mock_agy(tmp_path)
    adapter = AntigravityAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_AGY_MODE": mock_mode},
    )

    if mock_mode == "session_lost":
        ref = ProviderSessionRef(
            adapter_id="antigravity",
            profile_id="neon-low",
            project_id="proj-1",
            workspace_root=str(tmp_path),
            permission_scope=PermissionScope.READ_ONLY,
            native_session_id="conv-missing",
        )
        res = await adapter.resume_session(_request(tmp_path, session_ref=ref))
    else:
        res = await adapter.start_turn(_request(tmp_path))

    assert res.status == expected_status
    assert res.error_category == expected_cat


async def test_cancel_stops_slow_antigravity_while_sibling_completes(tmp_path: Path) -> None:
    mock_script = _write_mock_agy(tmp_path)
    slow_ad = AntigravityAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_AGY_MODE": "slow"},
    )
    fast_ad = AntigravityAdapter(base_argv=[sys.executable, str(mock_script)])

    slow_task = asyncio.create_task(slow_ad.start_turn(_request(tmp_path, attempt_id="att-s")))
    await asyncio.sleep(0.25)
    fast_task = asyncio.create_task(fast_ad.start_turn(_request(tmp_path, attempt_id="att-f")))
    t0 = time.monotonic()
    await slow_ad.cancel("att-s")

    slow_res, fast_res = await asyncio.gather(slow_task, fast_task)
    assert time.monotonic() - t0 < 5.0
    assert slow_res.status == TurnOutcomeStatus.CANCELLED
    assert slow_res.error_category == ErrorCategory.CANCELLED
    assert fast_res.status == TurnOutcomeStatus.COMPLETED


def test_phase0_antigravity_fixtures_match_classifier() -> None:
    neg = json.loads(
        Path("tests/fixtures/antigravity/negative-cases.json").read_text(encoding="utf-8")
    )
    inv_err = neg["cases"]["invalid_model"]["error_prefix"]
    assert classify_antigravity_error(
        "",
        inv_err,
        finished_reason="error",
        exit_code=1,
        timed_out=False,
        cancelled=False,
    ) == (TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL)

    to_err = neg["cases"]["print_timeout_1s"]["error"]
    assert classify_antigravity_error(
        "",
        to_err,
        finished_reason="print_timeout",
        exit_code=3,
        timed_out=False,
        cancelled=False,
    ) == (TurnOutcomeStatus.FAILED, ErrorCategory.TIMEOUT)
