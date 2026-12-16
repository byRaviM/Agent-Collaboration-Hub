"""Shared local HubService, background job runner, HubClient, and single-service bootstrap."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from hub import privacy
from hub.adapters.base import AgentAdapter
from hub.config import ConfigError, ProfileRegistry
from hub.contracts import (
    BillingMode,
    ErrorCategory,
    ModelProfile,
    PermissionScope,
    ProfileLimits,
    Role,
    TurnOutcomeStatus,
    TurnRequest,
    TurnResult,
)
from hub.db import HubStore, StoreError
from hub.discussion import DiscussionConfig, ReviewStyle
from hub.handover import HandoverManager
from hub.policy import (
    ClientPrincipal,
    PolicyError,
    authorize_operation,
    canonicalize_root,
    ensure_path_within_project,
)
from hub.report import render_report_markdown
from hub.scheduler import HubScheduler
from hub.transport import (
    InstanceLock,
    NamedPipeClient,
    NamedPipeServer,
    TransportError,
    pipe_name_for_state_dir,
)


class RpcError(RuntimeError):
    """Raised by HubClient when the service returns an error response."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def default_fake_profiles() -> list[ModelProfile]:
    """Return default offline profiles used when running with FakeAdapter."""
    return [
        ModelProfile(
            profile_id="fake-lead",
            adapter_id="fake",
            model="fake-model-a",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="fake-reviewer",
            adapter_id="fake",
            model="fake-model-b",
            reasoning_effort="medium",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


def default_live_profiles() -> list[ModelProfile]:
    """Return default subscription-only profiles for Codex and Antigravity CLIs."""
    return [
        ModelProfile(
            profile_id="codex-astra-low",
            adapter_id="codex",
            model="gpt-6.3-astra",
            reasoning_effort="low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="codex-astra-medium",
            adapter_id="codex",
            model="gpt-6.3-astra",
            reasoning_effort="medium",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="agy-neon-low",
            adapter_id="antigravity",
            model="gemini-4-neon-low",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="agy-neon-medium",
            adapter_id="antigravity",
            model="gemini-4-neon-medium",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="agy-neon-high",
            adapter_id="antigravity",
            model="gemini-4-neon-high",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


class HubService:
    """Single-instance local service owning durable state, policy, and background turns."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        adapters: dict[str, AgentAdapter] | None = None,
        profiles: list[ModelProfile] | None = None,
        instance_lock: InstanceLock | None = None,
        require_explicit_providers: bool = False,
    ) -> None:
        self._state_dir = Path(state_dir).resolve()
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._service_id = f"svc-{uuid.uuid4().hex[:12]}"
        self._pipe_name = pipe_name_for_state_dir(self._state_dir)
        self._auth_token = secrets.token_hex(32)
        self._worker_tokens: dict[str, ClientPrincipal] = {}
        self._lock = threading.RLock()
        self._instance_lock = instance_lock
        self._require_explicit_providers = require_explicit_providers

        self._store = HubStore(self._state_dir / "hub.sqlite")
        self._recovery_summary = self._store.reconcile_after_restart()
        self._adapters: dict[str, AgentAdapter] = adapters or {}
        if profiles is None:
            profiles = default_fake_profiles() if "fake" in self._adapters else []
        self._registry = ProfileRegistry(profiles)
        for p in self._registry.profiles:
            self._store.upsert_profile(p, config_revision=1)

        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._run_loop,
            name=f"hub-loop-{self._service_id}",
            daemon=True,
        )
        self._scheduler = HubScheduler(store=self._store, adapters=self._adapters)
        self._handover = HandoverManager(
            store=self._store,
            scheduler=self._scheduler,
            adapters=self._adapters,
            profiles={p.profile_id: p for p in self._registry.profiles},
        )
        self._active_jobs: dict[str, tuple[str, Future[Any]]] = {}
        self._pipe_server = NamedPipeServer(self._pipe_name, self._handle_rpc)
        self._stop_event = threading.Event()
        self._stopped = False

    @property
    def service_id(self) -> str:
        return self._service_id

    @property
    def pipe_name(self) -> str:
        return self._pipe_name

    @property
    def auth_token(self) -> str:
        return self._auth_token

    @property
    def store(self) -> HubStore:
        return self._store

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def start(self) -> None:
        """Start the background async worker loop, named-pipe server, and metadata files."""
        meta_path = self._state_dir / "service.meta.json"
        token_path = self._state_dir / "service.token"
        if meta_path.exists():
            meta_path.unlink()
        token_path.write_text(self._auth_token, encoding="utf-8")

        self._loop_thread.start()
        self._pipe_server.start()
        meta_path.write_text(
            json.dumps(
                {
                    "service_id": self._service_id,
                    "pipe_name": self._pipe_name,
                    "pid": os.getpid(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def stop(self) -> None:
        """Stop pipe server, cancel active background turns, and release store/lock."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            active = list(self._active_jobs.items())

        for attempt_id, (adapter_id, fut) in active:
            adapter = self._adapters.get(adapter_id)
            if adapter is not None:
                try:
                    c_fut = asyncio.run_coroutine_threadsafe(
                        adapter.cancel(attempt_id), self._loop
                    )
                    c_fut.result(timeout=2.0)
                except Exception:
                    pass
            if not fut.done():
                fut.cancel()

        self._pipe_server.stop()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=3.0)
        try:
            self._loop.close()
        except Exception:
            pass
        self._store.close()
        if self._instance_lock is not None:
            self._instance_lock.release()
        self._stop_event.set()

    def wait_until_stopped(self, timeout: float | None = None) -> bool:
        """Block until the service is stopped."""
        return self._stop_event.wait(timeout=timeout)

    def _authenticate(self, token: str | None) -> ClientPrincipal:
        if not token:
            raise PolicyError("missing auth_token")
        if hmac.compare_digest(token, self._auth_token):
            return ClientPrincipal(client_id="lead-client", role=Role.LEAD)
        with self._lock:
            for stored_tok, principal in self._worker_tokens.items():
                if hmac.compare_digest(token, stored_tok):
                    return principal
        raise PolicyError("invalid auth_token")

    def _handle_rpc(self, request: dict[str, Any]) -> dict[str, Any]:
        method = str(request.get("method", ""))
        params = request.get("params") or {}
        if not isinstance(params, dict):
            return {"ok": False, "error": {"code": "bad_request", "message": "params must be dict"}}

        try:
            principal = self._authenticate(request.get("auth_token"))
        except PolicyError as exc:
            return {"ok": False, "error": {"code": "unauthorized", "message": str(exc)}}

        try:
            result = self._dispatch(principal, method, params)
            return {"ok": True, "result": result}
        except PolicyError as exc:
            return {"ok": False, "error": {"code": "policy_denied", "message": str(exc)}}
        except (StoreError, ConfigError, KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}}

    def _require_project_and_run(
        self,
        principal: ClientPrincipal,
        operation: str,
        project_id: str,
        run_id: str | None = None,
        *,
        assignment_id: str | None = None,
        claimed_role: str | None = None,
        provided_generation: int | None = None,
        require_trusted: bool = True,
    ) -> tuple[Any, Any]:
        proj = self._store.get_project(project_id)
        if proj is None:
            raise StoreError(f"unregistered project: {project_id!r}")
        if require_trusted and not proj.trusted:
            raise PolicyError(f"project {project_id!r} is untrusted")

        run = None
        if run_id is not None:
            run = self._store.get_run(project_id, run_id)
            if run is None:
                raise StoreError(f"run {run_id!r} not found in project {project_id!r}")

        authorize_operation(
            principal,
            operation,
            project_id=project_id,
            run_id=run_id,
            assignment_id=assignment_id,
            claimed_role=claimed_role,
            expected_generation=run.leadership_generation if run else None,
            provided_generation=provided_generation,
        )
        return proj, run

    def _schedule_turn(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
        attempt_id: str,
        idempotency_key: str,
        profile: ModelProfile,
        workspace_root: str,
        permission_scope: PermissionScope,
        prompt: str,
        role: Role,
        adapter: AgentAdapter,
    ) -> None:
        turn_req = TurnRequest(
            project_id=project_id,
            run_id=run_id,
            task_id=assignment_id,
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            profile=profile,
            workspace_root=workspace_root,
            permission_scope=permission_scope,
            prompt=prompt,
            deadline_seconds=profile.limits.turn_timeout_seconds,
        )

        async def _runner() -> None:
            try:
                result = await adapter.start_turn(turn_req)
            except Exception as exc:
                result = TurnResult(
                    status=TurnOutcomeStatus.FAILED,
                    error_category=ErrorCategory.UNKNOWN,
                    error_message=str(exc),
                )
            try:
                self._store.record_turn_completion(
                    project_id=project_id,
                    attempt_id=attempt_id,
                    result=result,
                    author_role=role,
                    author_profile_id=profile.profile_id,
                    deliver_to_active_lead=True,
                )
            finally:
                with self._lock:
                    self._active_jobs.pop(attempt_id, None)

        fut = asyncio.run_coroutine_threadsafe(_runner(), self._loop)
        with self._lock:
            self._active_jobs[attempt_id] = (adapter.adapter_id, fut)

    def _dispatch(
        self,
        principal: ClientPrincipal,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        claimed_role = params.get("claimed_role")

        if method == "ping":
            authorize_operation(principal, "ping", claimed_role=claimed_role)
            return {
                "service_id": self._service_id,
                "pipe_name": self._pipe_name,
                "role": principal.role.value,
                "adapters": sorted(self._adapters.keys()),
            }

        if method == "list_profiles":
            authorize_operation(principal, "list_profiles", claimed_role=claimed_role)
            return {
                "profiles": [
                    {
                        "profile_id": p.profile_id,
                        "adapter_id": p.adapter_id,
                        "model": p.model,
                        "reasoning_effort": p.reasoning_effort,
                        "billing_mode": p.billing_mode.value,
                    }
                    for p in self._registry.profiles
                ]
            }

        if method == "register_project":
            project_id = str(params["project_id"])
            authorize_operation(
                principal,
                "register_project",
                project_id=project_id,
                claimed_role=claimed_role,
            )
            canon = canonicalize_root(str(params["root_path"]))
            rec = self._store.register_project(
                project_id=project_id,
                name=str(params.get("name") or project_id),
                canonical_root=str(canon),
                trusted=bool(params.get("trusted", True)),
            )
            return {
                "project_id": rec.project_id,
                "name": rec.name,
                "canonical_root": rec.canonical_root,
                "trusted": rec.trusted,
            }

        if method == "list_projects":
            authorize_operation(principal, "list_projects", claimed_role=claimed_role)
            return {
                "projects": [
                    {
                        "project_id": p.project_id,
                        "name": p.name,
                        "canonical_root": p.canonical_root,
                        "trusted": p.trusted,
                    }
                    for p in self._store.list_projects()
                ]
            }

        if method == "open_run":
            project_id = str(params["project_id"])
            self._require_project_and_run(
                principal,
                "open_run",
                project_id,
                claimed_role=claimed_role,
                require_trusted=True,
            )
            lead_profile_id = str(params["lead_profile_id"])
            profile = self._registry.get(lead_profile_id)
            self._store.upsert_profile(profile, config_revision=1)
            run_id = str(params.get("run_id") or f"run-{uuid.uuid4().hex[:10]}")
            run = self._store.create_run(
                run_id=run_id,
                project_id=project_id,
                config_revision=1,
                lead_profile_id=lead_profile_id,
                objective=str(params["objective"]),
            )
            return {
                "run_id": run.run_id,
                "project_id": run.project_id,
                "lead_profile_id": run.lead_profile_id,
                "leadership_generation": run.leadership_generation,
                "objective": run.objective,
                "status": run.status,
            }

        if method == "inspect_status":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            _, run = self._require_project_and_run(
                principal,
                "inspect_status",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            assignments = self._store.list_assignments(project_id, run_id=run_id)
            attempts = [
                a for a in self._store.list_attempts(project_id) if a.run_id == run_id
            ]
            return {
                "run": {
                    "run_id": run.run_id,
                    "project_id": run.project_id,
                    "lead_profile_id": run.lead_profile_id,
                    "leadership_generation": run.leadership_generation,
                    "objective": run.objective,
                    "status": run.status,
                },
                "assignments": [
                    {
                        "assignment_id": a.assignment_id,
                        "task_name": a.task_name,
                        "role": a.role.value,
                        "assigned_profile_id": a.assigned_profile_id,
                        "status": a.status.value,
                    }
                    for a in assignments
                ],
                "attempts": [
                    {
                        "attempt_id": att.attempt_id,
                        "assignment_id": att.assignment_id,
                        "profile_id": att.profile_id,
                        "status": att.status.value,
                        "answer": att.answer,
                    }
                    for att in attempts
                ],
            }

        if method in ("consult", "delegate"):
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            proj, run = self._require_project_and_run(
                principal,
                method,
                project_id,
                run_id,
                claimed_role=claimed_role,
                provided_generation=params.get("leadership_generation"),
                require_trusted=True,
            )
            if run.paused_for_handover:
                raise PolicyError("run is paused for leadership handover; retry after transfer")
            action_id = params.get("action_id")
            if action_id is not None:
                self._store.record_action_once(
                    project_id=project_id,
                    run_id=run_id,
                    action_id=str(action_id),
                    kind=method,
                )
            profile_id = str(params["profile_id"])
            profile = self._registry.get(profile_id)
            if self._require_explicit_providers and not self._store.is_project_provider_enabled(
                project_id, profile.adapter_id
            ):
                raise PolicyError(
                    f"provider {profile.adapter_id!r} is not enabled for project {project_id!r}; "
                    "review disclosure and enable explicitly first"
                )
            adapter = self._adapters.get(profile.adapter_id)
            if adapter is None:
                raise ConfigError(f"adapter {profile.adapter_id!r} is not loaded")

            workspace_candidate = params.get("workspace_path") or proj.canonical_root
            safe_ws = ensure_path_within_project(
                str(workspace_candidate),
                Path(proj.canonical_root),
                trusted=proj.trusted,
            )

            default_scope = (
                PermissionScope.READ_ONLY if method == "consult" else PermissionScope.READ_ONLY
            )
            scope = PermissionScope(params.get("permission_scope") or default_scope.value)
            role = Role.REVIEWER if method == "consult" else Role.WORKER

            assignment_id = str(params.get("assignment_id") or f"asgn-{uuid.uuid4().hex[:10]}")
            attempt_id = str(params.get("attempt_id") or f"att-{uuid.uuid4().hex[:10]}")
            idem_key = str(params.get("idempotency_key") or f"idem-{uuid.uuid4().hex[:10]}")

            self._store.create_assignment(
                assignment_id=assignment_id,
                project_id=project_id,
                run_id=run_id,
                task_name=str(params["task_name"]),
                role=role,
                assigned_profile_id=profile.profile_id,
                workspace_root=str(safe_ws),
                permission_scope=scope,
            )
            attempt, created = self._store.dispatch_attempt(
                attempt_id=attempt_id,
                project_id=project_id,
                run_id=run_id,
                assignment_id=assignment_id,
                profile_id=profile.profile_id,
                model=profile.model,
                workspace_root=str(safe_ws),
                permission_scope=scope,
                idempotency_key=idem_key,
            )
            if created:
                self._schedule_turn(
                    project_id=project_id,
                    run_id=run_id,
                    assignment_id=assignment_id,
                    attempt_id=attempt.attempt_id,
                    idempotency_key=idem_key,
                    profile=profile,
                    workspace_root=str(safe_ws),
                    permission_scope=scope,
                    prompt=str(params["prompt"]),
                    role=role,
                    adapter=adapter,
                )
            return {
                "job_id": attempt.attempt_id,
                "attempt_id": attempt.attempt_id,
                "assignment_id": assignment_id,
                "status": attempt.status.value,
                "created": created,
            }

        if method == "reply":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            self._require_project_and_run(
                principal,
                "reply",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=True,
            )
            msg = self._store.append_message(
                project_id=project_id,
                run_id=run_id,
                assignment_id=params.get("assignment_id"),
                attempt_id=params.get("attempt_id"),
                author_role=Role.LEAD,
                author_profile_id=params.get("author_profile_id"),
                body=str(params["body"]),
            )
            return {"message_id": msg.message_id}

        if method == "fetch_results":
            project_id = str(params["project_id"])
            attempt_id = str(params["attempt_id"])
            self._require_project_and_run(
                principal,
                "fetch_results",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            att = self._store.get_attempt(project_id, attempt_id)
            if att is None:
                raise StoreError(f"attempt {attempt_id!r} not found in project {project_id!r}")
            return {
                "attempt": {
                    "attempt_id": att.attempt_id,
                    "assignment_id": att.assignment_id,
                    "run_id": att.run_id,
                    "profile_id": att.profile_id,
                    "status": att.status.value,
                    "answer": att.answer,
                    "error_category": att.error_category.value if att.error_category else None,
                    "error_message": att.error_message,
                }
            }

        if method == "read_messages":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            self._require_project_and_run(
                principal,
                "read_messages",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            msgs = self._store.list_messages(project_id, run_id=run_id)
            return {
                "messages": [
                    {
                        "message_id": m.message_id,
                        "assignment_id": m.assignment_id,
                        "attempt_id": m.attempt_id,
                        "author_role": m.author_role,
                        "author_profile_id": m.author_profile_id,
                        "body": m.body,
                        "created_at": m.created_at,
                    }
                    for m in msgs
                ]
            }

        if method == "cancel_job":
            project_id = str(params["project_id"])
            attempt_id = str(params["attempt_id"])
            self._require_project_and_run(
                principal,
                "cancel_job",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            att = self._store.get_attempt(project_id, attempt_id)
            if att is None:
                raise StoreError(f"attempt {attempt_id!r} not found in project {project_id!r}")
            with self._lock:
                entry = self._active_jobs.get(attempt_id)
            if entry is not None:
                adapter_id, _ = entry
                adapter = self._adapters.get(adapter_id)
                if adapter is not None:
                    fut = asyncio.run_coroutine_threadsafe(
                        adapter.cancel(attempt_id), self._loop
                    )
                    fut.result(timeout=3.0)
            return {"attempt_id": attempt_id, "cancel_requested": entry is not None}

        if method == "run_discussion":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            proj, run = self._require_project_and_run(
                principal,
                "run_discussion",
                project_id,
                run_id,
                claimed_role=claimed_role,
                provided_generation=params.get("leadership_generation"),
                require_trusted=True,
            )
            lead_profile = self._registry.get(run.lead_profile_id)
            reviewer_profile = self._registry.get(str(params["reviewer_profile_id"]))
            workspace_candidate = params.get("workspace_path") or proj.canonical_root
            safe_ws = ensure_path_within_project(
                str(workspace_candidate),
                Path(proj.canonical_root),
                trusted=proj.trusted,
            )
            scope = PermissionScope(
                params.get("permission_scope") or PermissionScope.READ_ONLY.value
            )
            cfg = DiscussionConfig(
                max_rounds=int(params.get("max_rounds", 3)),
                turn_timeout_seconds=int(params.get("turn_timeout_seconds", 120)),
                attempt_prefix=params.get("attempt_prefix"),
                min_followups=int(params.get("min_followups", 0)),
                review_style=ReviewStyle(params.get("review_style") or ReviewStyle.STANDARD.value),
            )
            fut = asyncio.run_coroutine_threadsafe(
                self._scheduler.run_consult_discussion(
                    project_id=project_id,
                    run_id=run_id,
                    task_name=str(params["task_name"]),
                    lead_profile=lead_profile,
                    reviewer_profile=reviewer_profile,
                    workspace_root=str(safe_ws),
                    permission_scope=scope,
                    objective=str(params["objective"]),
                    constraints=tuple(params.get("constraints") or ()),
                    context_excerpts=tuple(params.get("context_excerpts") or ()),
                    lead_preferred_answer=params.get("lead_preferred_answer"),
                    config=cfg,
                ),
                self._loop,
            )
            outcome = fut.result(timeout=float(cfg.turn_timeout_seconds) * (cfg.max_rounds + 2))
            return {
                "stop_reason": outcome.stop_reason.value,
                "rounds_completed": outcome.rounds_completed,
                "reviewer_session_ids": list(outcome.reviewer_session_ids),
                "report": outcome.report.to_dict(),
                "markdown": render_report_markdown(outcome.report),
            }

        if method == "transfer_leadership":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            proj, _ = self._require_project_and_run(
                principal,
                "transfer_leadership",
                project_id,
                run_id,
                claimed_role=claimed_role,
                provided_generation=params.get("leadership_generation"),
                require_trusted=True,
            )
            fut = asyncio.run_coroutine_threadsafe(
                self._handover.transfer_leadership(
                    project_id=project_id,
                    run_id=run_id,
                    to_profile_id=str(params["to_profile_id"]),
                    workspace_root=proj.canonical_root,
                    idempotency_key=str(
                        params.get("idempotency_key") or f"ho-idem-{uuid.uuid4().hex[:8]}"
                    ),
                    constraints=tuple(params.get("constraints") or ()),
                    branch_references=tuple(params.get("branch_references") or ()),
                    test_results=tuple(params.get("test_results") or ()),
                    ack_attempt_id=params.get("ack_attempt_id"),
                    timeout_seconds=int(params.get("timeout_seconds", 90)),
                ),
                self._loop,
            )
            return fut.result(timeout=float(params.get("timeout_seconds", 90)) + 15.0)

        if method == "attach_run":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            self._require_project_and_run(
                principal,
                "attach_run",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            return self._handover.attach_view(project_id=project_id, run_id=run_id)

        if method == "preview_provider_disclosure":
            project_id = str(params["project_id"])
            proj, _ = self._require_project_and_run(
                principal,
                "preview_provider_disclosure",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            adapter_id = str(params["adapter_id"])
            return {
                "project_id": project_id,
                "recipient": adapter_id,
                "workspace": proj.canonical_root,
                "allowed_context": str(params.get("allowed_context") or "Scoped task context only"),
                "enabled": self._store.is_project_provider_enabled(project_id, adapter_id),
            }

        if method == "enable_project_provider":
            project_id = str(params["project_id"])
            self._require_project_and_run(
                principal,
                "enable_project_provider",
                project_id,
                claimed_role=claimed_role,
                require_trusted=True,
            )
            return self._store.enable_project_provider(
                project_id=project_id,
                adapter_id=str(params["adapter_id"]),
                recipient_label=str(params.get("recipient_label") or params["adapter_id"]),
                allowed_context=str(params.get("allowed_context") or "Scoped task context only"),
                enabled=bool(params.get("enabled", True)),
            )

        if method == "export_project_data":
            project_id = str(params["project_id"])
            self._require_project_and_run(
                principal,
                "export_project_data",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            return self._store.export_project_data(project_id)

        if method == "preview_project_deletion":
            project_id = str(params["project_id"])
            self._require_project_and_run(
                principal,
                "preview_project_deletion",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            return self._store.preview_project_deletion(project_id)

        if method == "delete_project_data":
            project_id = str(params["project_id"])
            self._require_project_and_run(
                principal,
                "delete_project_data",
                project_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            return self._store.delete_project_data(
                project_id,
                confirm_project_id=str(params["confirm_project_id"]),
            )

        if method == "export_report":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            _, run = self._require_project_and_run(
                principal,
                "export_report",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            msgs = self._store.list_messages(project_id, run_id=run_id)
            decisions = self._store.list_decisions(project_id, run_id=run_id)
            latest = self._scheduler.latest_report(project_id, run_id)
            out: dict[str, Any] = {
                "run_id": run.run_id,
                "objective": run.objective,
                "lead_profile_id": run.lead_profile_id,
                "decisions": [{"title": d.title, "rationale": d.rationale} for d in decisions],
                "messages": [{"author_role": m.author_role, "body": m.body} for m in msgs],
            }
            if latest is not None:
                out["consolidated_report"] = latest.to_dict()
                out["markdown"] = render_report_markdown(latest)
            return dict(privacy.redact_structure(out))

        if method == "mint_worker_token":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            assignment_id = str(params["assignment_id"])
            self._require_project_and_run(
                principal,
                "mint_worker_token",
                project_id,
                run_id,
                claimed_role=claimed_role,
                require_trusted=True,
            )
            asgn = self._store.get_assignment(project_id, assignment_id)
            if asgn is None or asgn.run_id != run_id:
                raise StoreError(f"assignment {assignment_id!r} not found in run {run_id!r}")
            token = secrets.token_hex(24)
            worker_principal = ClientPrincipal(
                client_id=f"worker:{assignment_id}",
                role=Role.WORKER,
                allowed_project_ids=frozenset({project_id}),
                scoped_run_id=run_id,
                scoped_assignment_id=assignment_id,
            )
            with self._lock:
                self._worker_tokens[token] = worker_principal
            return {"worker_token": token, "pipe_name": self._pipe_name}

        if method == "inspect_own_assignment":
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            assignment_id = str(params["assignment_id"])
            self._require_project_and_run(
                principal,
                "inspect_own_assignment",
                project_id,
                run_id,
                assignment_id=assignment_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            asgn = self._store.get_assignment(project_id, assignment_id)
            if asgn is None or asgn.run_id != run_id:
                raise StoreError(f"assignment {assignment_id!r} not found")
            return {
                "assignment": {
                    "assignment_id": asgn.assignment_id,
                    "project_id": asgn.project_id,
                    "run_id": asgn.run_id,
                    "task_name": asgn.task_name,
                    "role": asgn.role.value,
                    "permission_scope": asgn.permission_scope.value,
                    "status": asgn.status.value,
                }
            }

        if method in ("report_progress", "submit_findings", "ask_question"):
            project_id = str(params["project_id"])
            run_id = str(params["run_id"])
            assignment_id = str(params["assignment_id"])
            self._require_project_and_run(
                principal,
                method,
                project_id,
                run_id,
                assignment_id=assignment_id,
                claimed_role=claimed_role,
                require_trusted=False,
            )
            asgn = self._store.get_assignment(project_id, assignment_id)
            if asgn is None or asgn.run_id != run_id:
                raise StoreError(f"assignment {assignment_id!r} not found")
            prefix = f"[{method}] " if method != "report_progress" else "[progress] "
            msg = self._store.append_message(
                project_id=project_id,
                run_id=run_id,
                assignment_id=assignment_id,
                attempt_id=params.get("attempt_id"),
                author_role=Role.WORKER,
                author_profile_id=asgn.assigned_profile_id,
                body=prefix + str(params["message"]),
            )
            return {"message_id": msg.message_id, "status": "recorded"}

        if method == "shutdown":
            authorize_operation(principal, "shutdown", claimed_role=claimed_role)
            threading.Thread(target=self.stop, daemon=True).start()
            return {"stopping": True}

        raise ValueError(f"unknown method: {method!r}")


class HubClient:
    """Thin typed client calling HubService over Windows named pipes."""

    def __init__(self, *, pipe_name: str, auth_token: str, connect_timeout: float = 5.0) -> None:
        self._pipe_name = pipe_name
        self._auth_token = auth_token
        self._pipe = NamedPipeClient(pipe_name, connect_timeout=connect_timeout)

    @property
    def pipe_name(self) -> str:
        return self._pipe_name

    def __enter__(self) -> HubClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the named-pipe connection."""
        self._pipe.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute an authenticated RPC method against HubService."""
        resp = self._pipe.call(
            {
                "method": method,
                "auth_token": self._auth_token,
                "params": params or {},
            }
        )
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise RpcError(str(err.get("code", "error")), str(err.get("message", "unknown error")))
        return dict(resp.get("result") or {})

    def ping(self) -> dict[str, Any]:
        return self.call("ping")

    def list_profiles(self) -> list[dict[str, Any]]:
        return list(self.call("list_profiles")["profiles"])

    def register_project(
        self,
        *,
        project_id: str,
        name: str,
        root_path: str,
        trusted: bool = True,
    ) -> dict[str, Any]:
        return self.call(
            "register_project",
            {"project_id": project_id, "name": name, "root_path": root_path, "trusted": trusted},
        )

    def list_projects(self) -> list[dict[str, Any]]:
        return list(self.call("list_projects")["projects"])

    def open_run(
        self,
        *,
        project_id: str,
        lead_profile_id: str,
        objective: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "lead_profile_id": lead_profile_id,
            "objective": objective,
        }
        if run_id is not None:
            payload["run_id"] = run_id
        return self.call("open_run", payload)

    def inspect_status(self, *, project_id: str, run_id: str) -> dict[str, Any]:
        return self.call("inspect_status", {"project_id": project_id, "run_id": run_id})

    def consult(
        self,
        *,
        project_id: str,
        run_id: str,
        profile_id: str,
        task_name: str,
        prompt: str,
        workspace_path: str | None = None,
        idempotency_key: str | None = None,
        attempt_id: str | None = None,
        action_id: str | None = None,
        leadership_generation: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "run_id": run_id,
            "profile_id": profile_id,
            "task_name": task_name,
            "prompt": prompt,
        }
        for k, v in (
            ("workspace_path", workspace_path),
            ("idempotency_key", idempotency_key),
            ("attempt_id", attempt_id),
            ("action_id", action_id),
            ("leadership_generation", leadership_generation),
        ):
            if v is not None:
                payload[k] = v
        return self.call("consult", payload)

    def delegate(
        self,
        *,
        project_id: str,
        run_id: str,
        profile_id: str,
        task_name: str,
        prompt: str,
        permission_scope: str = PermissionScope.READ_ONLY.value,
        workspace_path: str | None = None,
        idempotency_key: str | None = None,
        attempt_id: str | None = None,
        action_id: str | None = None,
        leadership_generation: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "run_id": run_id,
            "profile_id": profile_id,
            "task_name": task_name,
            "prompt": prompt,
            "permission_scope": permission_scope,
        }
        for k, v in (
            ("workspace_path", workspace_path),
            ("idempotency_key", idempotency_key),
            ("attempt_id", attempt_id),
            ("action_id", action_id),
            ("leadership_generation", leadership_generation),
        ):
            if v is not None:
                payload[k] = v
        return self.call("delegate", payload)

    def reply(self, *, project_id: str, run_id: str, body: str) -> dict[str, Any]:
        return self.call("reply", {"project_id": project_id, "run_id": run_id, "body": body})

    def fetch_results(self, *, project_id: str, attempt_id: str) -> dict[str, Any]:
        return self.call("fetch_results", {"project_id": project_id, "attempt_id": attempt_id})

    def read_messages(self, *, project_id: str, run_id: str) -> dict[str, Any]:
        return self.call("read_messages", {"project_id": project_id, "run_id": run_id})

    def cancel_job(self, *, project_id: str, attempt_id: str) -> dict[str, Any]:
        return self.call("cancel_job", {"project_id": project_id, "attempt_id": attempt_id})

    def export_report(self, *, project_id: str, run_id: str) -> dict[str, Any]:
        return self.call("export_report", {"project_id": project_id, "run_id": run_id})

    def transfer_leadership(
        self,
        *,
        project_id: str,
        run_id: str,
        to_profile_id: str,
        idempotency_key: str | None = None,
        constraints: list[str] | None = None,
        branch_references: list[str] | None = None,
        test_results: list[str] | None = None,
        ack_attempt_id: str | None = None,
        leadership_generation: int | None = None,
        timeout_seconds: int = 90,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "run_id": run_id,
            "to_profile_id": to_profile_id,
            "constraints": constraints or [],
            "branch_references": branch_references or [],
            "test_results": test_results or [],
            "timeout_seconds": timeout_seconds,
        }
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if ack_attempt_id is not None:
            payload["ack_attempt_id"] = ack_attempt_id
        if leadership_generation is not None:
            payload["leadership_generation"] = leadership_generation
        return self.call("transfer_leadership", payload)

    def attach_run(self, *, project_id: str, run_id: str) -> dict[str, Any]:
        return self.call("attach_run", {"project_id": project_id, "run_id": run_id})

    def preview_provider_disclosure(
        self,
        *,
        project_id: str,
        adapter_id: str,
        allowed_context: str = "Scoped task context only",
    ) -> dict[str, Any]:
        return self.call(
            "preview_provider_disclosure",
            {
                "project_id": project_id,
                "adapter_id": adapter_id,
                "allowed_context": allowed_context,
            },
        )

    def enable_project_provider(
        self,
        *,
        project_id: str,
        adapter_id: str,
        recipient_label: str,
        allowed_context: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        return self.call(
            "enable_project_provider",
            {
                "project_id": project_id,
                "adapter_id": adapter_id,
                "recipient_label": recipient_label,
                "allowed_context": allowed_context,
                "enabled": enabled,
            },
        )

    def run_discussion(
        self,
        *,
        project_id: str,
        run_id: str,
        reviewer_profile_id: str,
        task_name: str,
        objective: str,
        constraints: list[str] | None = None,
        context_excerpts: list[str] | None = None,
        lead_preferred_answer: str | None = None,
        permission_scope: str = PermissionScope.READ_ONLY.value,
        workspace_path: str | None = None,
        max_rounds: int = 3,
        attempt_prefix: str | None = None,
        min_followups: int = 0,
        review_style: str = ReviewStyle.STANDARD.value,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "run_id": run_id,
            "reviewer_profile_id": reviewer_profile_id,
            "task_name": task_name,
            "objective": objective,
            "constraints": constraints or [],
            "context_excerpts": context_excerpts or [],
            "permission_scope": permission_scope,
            "max_rounds": max_rounds,
            "min_followups": min_followups,
            "review_style": review_style,
        }
        if lead_preferred_answer is not None:
            payload["lead_preferred_answer"] = lead_preferred_answer
        if workspace_path is not None:
            payload["workspace_path"] = workspace_path
        if attempt_prefix is not None:
            payload["attempt_prefix"] = attempt_prefix
        return self.call("run_discussion", payload)

    def mint_worker_token(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
    ) -> dict[str, Any]:
        return self.call(
            "mint_worker_token",
            {"project_id": project_id, "run_id": run_id, "assignment_id": assignment_id},
        )

    def inspect_own_assignment(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
    ) -> dict[str, Any]:
        return self.call(
            "inspect_own_assignment",
            {"project_id": project_id, "run_id": run_id, "assignment_id": assignment_id},
        )

    def report_progress(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
        message: str,
    ) -> dict[str, Any]:
        return self.call(
            "report_progress",
            {
                "project_id": project_id,
                "run_id": run_id,
                "assignment_id": assignment_id,
                "message": message,
            },
        )

    def submit_findings(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
        message: str,
    ) -> dict[str, Any]:
        return self.call(
            "submit_findings",
            {
                "project_id": project_id,
                "run_id": run_id,
                "assignment_id": assignment_id,
                "message": message,
            },
        )

    def ask_question(
        self,
        *,
        project_id: str,
        run_id: str,
        assignment_id: str,
        message: str,
    ) -> dict[str, Any]:
        return self.call(
            "ask_question",
            {
                "project_id": project_id,
                "run_id": run_id,
                "assignment_id": assignment_id,
                "message": message,
            },
        )


def connect_existing_client(state_dir: Path | str, *, timeout: float = 5.0) -> HubClient:
    """Connect to an already-running HubService owning state_dir."""
    base = Path(state_dir).resolve()
    meta_path = base / "service.meta.json"
    token_path = base / "service.token"
    deadline = time.monotonic() + timeout
    while True:
        if meta_path.exists() and token_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                token = token_path.read_text(encoding="utf-8").strip()
                if meta.get("pipe_name") and token:
                    return HubClient(
                        pipe_name=str(meta["pipe_name"]),
                        auth_token=token,
                        connect_timeout=max(0.5, deadline - time.monotonic()),
                    )
            except (json.JSONDecodeError, OSError, TransportError):
                pass
        if time.monotonic() >= deadline:
            raise TransportError(f"timed out waiting for HubService metadata in {base}")
        time.sleep(0.05)


def connect_or_start_service(
    state_dir: Path | str,
    *,
    adapter_factory: Callable[[], dict[str, AgentAdapter]] | None = None,
    profiles: list[ModelProfile] | None = None,
    require_explicit_providers: bool = False,
) -> tuple[HubClient, HubService | None]:
    """Acquire the single-instance lock or connect to the winning HubService."""
    base = Path(state_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    lock = InstanceLock(base / "service.lock")
    if lock.try_acquire():
        adapters = adapter_factory() if adapter_factory else {}
        svc = HubService(
            base,
            adapters=adapters,
            profiles=profiles,
            instance_lock=lock,
            require_explicit_providers=require_explicit_providers,
        )
        svc.start()
        client = HubClient(pipe_name=svc.pipe_name, auth_token=svc.auth_token)
        return client, svc
    client = connect_existing_client(base, timeout=10.0)
    return client, None
