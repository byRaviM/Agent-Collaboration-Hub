"""Offline contract and error-translation tests for CodexAdapter."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from hub.adapters.base import CapabilityError
from hub.adapters.codex import CodexAdapter, classify_codex_error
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


def _write_mock_codex(tmp_path: Path) -> Path:
    script = tmp_path / "mock_codex.py"
    script.write_text(
        """
import json, os, sys, time

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.178.0-mock")
    sys.exit(0)

# Assert API keys are stripped
for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
    if k in os.environ:
        sys.stderr.write(f"FORBIDDEN_ENV:{k}\\n")
        sys.exit(99)

prompt = sys.stdin.read()
mode = os.environ.get("MOCK_CODEX_MODE", "success")

if "--ignore-user-config" not in args or "--ignore-rules" not in args:
    sys.stderr.write("missing ignore flags\\n")
    sys.exit(98)

if mode == "empty_zero":
    sys.exit(0)

if mode == "auth_error":
    sys.stderr.write("Error: Not logged in. Run `codex login` or set CODEX_API_KEY.\\n")
    sys.exit(1)

if mode == "invalid_model":
    msg = "The 'bad-model' model is not supported when using Codex with a ChatGPT account."
    print(json.dumps({"type": "thread.started", "thread_id": "t-bad-model"}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "error", "message": msg}))
    print(json.dumps({"type": "turn.failed", "error": {"message": msg}}))
    sys.exit(1)

if mode == "quota_error":
    q_msg = "ChatGPT usage limit reached for quota window."
    print(json.dumps({"type": "thread.started", "thread_id": "t-quota"}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "turn.failed", "error": {"message": q_msg}}))
    sys.exit(1)

if mode == "session_lost":
    print(json.dumps({"type": "error", "message": "thread not found: expired session"}))
    sys.exit(1)

if mode == "slow":
    print(json.dumps({"type": "thread.started", "thread_id": "t-slow"}), flush=True)
    print(json.dumps({"type": "turn.started"}), flush=True)
    time.sleep(20)
    sys.exit(0)

is_resume = "resume" in args
if is_resume:
    idx = args.index("--json")
    tid = args[idx + 1]
    msg = f"resumed({tid}): {prompt} | argv={args}"
else:
    tid = "thread-mock-001"
    msg = f"fresh({tid}): {prompt} | argv={args}"

if mode == "denied_write":
    sys.stderr.write("ERROR codex_app_server: client approval request failed\\n")
    print(json.dumps({"type": "thread.started", "thread_id": tid}))
    print(json.dumps({"type": "turn.started"}))
    cmd_item = {
        "type": "command_execution",
        "command": "powershell ...",
        "status": "failed",
        "exit_code": None,
        "aggregated_output": "",
    }
    print(json.dumps({"type": "item.completed", "item": cmd_item}))
    msg_item = {"type": "agent_message", "text": "Write rejected in read-only sandbox."}
    print(json.dumps({"type": "item.completed", "item": msg_item}))
    print(json.dumps({"type": "turn.completed"}))
    sys.exit(0)

if mode == "large_unicode":
    msg = "ø中🚀-" + ("x" * 140000)

sys.stderr.write("WARNING: diagnostic noise on stderr\\n")
print(json.dumps({"type": "thread.started", "thread_id": tid}))
print(json.dumps({"type": "turn.started"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}))
print(json.dumps({"type": "turn.completed"}))
sys.exit(0)
""",
        encoding="utf-8",
    )
    return script


def _profile(model: str = "gpt-6.3-astra", effort: str = "low") -> ModelProfile:
    return ModelProfile(
        profile_id="codex-low",
        adapter_id="codex",
        model=model,
        reasoning_effort=effort,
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


async def test_probe_start_and_resume_with_restricted_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-pass")
    mock_script = _write_mock_codex(tmp_path)
    adapter = CodexAdapter(base_argv=[sys.executable, str(mock_script)])

    probe = await adapter.probe()
    assert probe.available is True
    assert "0.178.0-mock" in probe.version
    assert probe.capabilities.native_resume is True
    assert probe.capabilities.enforced_read_only is True

    events: list[NormalizedEvent] = []

    async def on_ev(ev: NormalizedEvent) -> None:
        events.append(ev)

    res1 = await adapter.start_turn(_request(tmp_path), on_event=on_ev)
    assert res1.status == TurnOutcomeStatus.COMPLETED
    assert res1.session_ref is not None
    assert res1.session_ref.native_session_id == "thread-mock-001"
    assert "--sandbox" in res1.answer and "read-only" in res1.answer
    assert [e.kind for e in events] == [
        EventKind.TURN_STARTED,
        EventKind.MESSAGE_DELTA,
        EventKind.TURN_COMPLETED,
    ]
    assert res1.usage.input_tokens is None

    res2 = await adapter.resume_session(
        _request(
            tmp_path,
            attempt_id="att-2",
            prompt="Follow up",
            session_ref=res1.session_ref,
        )
    )
    assert res2.status == TurnOutcomeStatus.COMPLETED
    assert "resumed(thread-mock-001): Follow up" in res2.answer

    # Cross-project session_ref must fail closed
    with pytest.raises(CapabilityError):
        await adapter.resume_session(
            _request(
                tmp_path,
                attempt_id="att-bad",
                project_id="proj-other",
                session_ref=res1.session_ref,
            )
        )


async def test_handles_large_unicode_and_denied_write_events(tmp_path: Path) -> None:
    mock_script = _write_mock_codex(tmp_path)

    adapter_big = CodexAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_CODEX_MODE": "large_unicode"},
    )
    res_big = await adapter_big.start_turn(_request(tmp_path, attempt_id="att-big"))
    assert res_big.status == TurnOutcomeStatus.COMPLETED
    assert res_big.answer.startswith("ø中🚀-")
    assert len(res_big.answer) > 130000

    adapter_den = CodexAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_CODEX_MODE": "denied_write"},
    )
    res_den = await adapter_den.start_turn(_request(tmp_path, attempt_id="att-den"))
    assert res_den.status == TurnOutcomeStatus.COMPLETED
    assert any(ev.kind == EventKind.TOOL_DENIED for ev in res_den.events)


@pytest.mark.parametrize(
    ("mock_mode", "expected_status", "expected_cat"),
    [
        ("empty_zero", TurnOutcomeStatus.FAILED, ErrorCategory.TRANSPORT),
        ("auth_error", TurnOutcomeStatus.FAILED, ErrorCategory.AUTH),
        ("invalid_model", TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL),
        ("quota_error", TurnOutcomeStatus.FAILED, ErrorCategory.QUOTA),
        ("session_lost", TurnOutcomeStatus.SESSION_EXPIRED, ErrorCategory.SESSION_EXPIRED),
    ],
)
async def test_translates_errors_without_treating_empty_zero_as_success(
    tmp_path: Path,
    mock_mode: str,
    expected_status: TurnOutcomeStatus,
    expected_cat: ErrorCategory,
) -> None:
    mock_script = _write_mock_codex(tmp_path)
    adapter = CodexAdapter(
        base_argv=[sys.executable, str(mock_script)],
        extra_env={"MOCK_CODEX_MODE": mock_mode},
    )

    if mock_mode == "session_lost":
        ref = ProviderSessionRef(
            adapter_id="codex",
            profile_id="codex-low",
            project_id="proj-1",
            workspace_root=str(tmp_path),
            permission_scope=PermissionScope.READ_ONLY,
            native_session_id="missing-thread",
        )
        res = await adapter.resume_session(_request(tmp_path, session_ref=ref))
    else:
        res = await adapter.start_turn(_request(tmp_path))

    assert res.status == expected_status
    assert res.error_category == expected_cat


async def test_cancel_stops_slow_codex_while_sibling_completes(tmp_path: Path) -> None:
    mock_script = _write_mock_codex(tmp_path)
    slow_script = tmp_path / "mock_codex_slow.py"
    slow_script.write_text(
        mock_script.read_text(encoding="utf-8").replace(
            'os.environ.get("MOCK_CODEX_MODE", "success")',
            '"slow"',
        ),
        encoding="utf-8",
    )
    slow_adapter = CodexAdapter(base_argv=[sys.executable, str(slow_script)])
    fast_adapter = CodexAdapter(base_argv=[sys.executable, str(mock_script)])

    slow_task = asyncio.create_task(slow_adapter.start_turn(_request(tmp_path, attempt_id="att-s")))
    await asyncio.sleep(0.25)
    fast_task = asyncio.create_task(fast_adapter.start_turn(_request(tmp_path, attempt_id="att-f")))
    await slow_adapter.cancel("att-s")

    slow_res, fast_res = await asyncio.gather(slow_task, fast_task)
    assert slow_res.status == TurnOutcomeStatus.CANCELLED
    assert slow_res.error_category == ErrorCategory.CANCELLED
    assert fast_res.status == TurnOutcomeStatus.COMPLETED


def test_phase0_codex_fixtures_match_classifier() -> None:
    neg = json.loads(Path("tests/fixtures/codex/negative-cases.json").read_text(encoding="utf-8"))
    inv_msg = neg["cases"]["invalid_model"]["error_message"]
    status, cat = classify_codex_error("", [inv_msg], timed_out=False, cancelled=False)
    assert (status, cat) == (TurnOutcomeStatus.FAILED, ErrorCategory.INVALID_MODEL)

    auth_err = neg["cases"]["unavailable_account_empty_codex_home"]["stderr_error"]
    status2, cat2 = classify_codex_error(auth_err, [], timed_out=False, cancelled=False)
    assert (status2, cat2) == (TurnOutcomeStatus.FAILED, ErrorCategory.AUTH)
