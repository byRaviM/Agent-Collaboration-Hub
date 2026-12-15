"""Tests for privacy disclosure, explicit provider opt-in, redaction, export, and deletion."""

from __future__ import annotations

from pathlib import Path

import pytest

from hub.contracts import BillingMode, ModelProfile, ProfileLimits, Role
from hub.db import HubStore
from hub.privacy import redact_sensitive_text
from hub.service import RpcError, connect_or_start_service
from tests.fakes.adapter import FakeAdapter


def _profiles() -> list[ModelProfile]:
    return [
        ModelProfile(
            profile_id="fake-lead",
            adapter_id="fake",
            model="fake-model-a",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
        ModelProfile(
            profile_id="fake-rev",
            adapter_id="fake",
            model="fake-model-b",
            billing_mode=BillingMode.SUBSCRIPTION,
            limits=ProfileLimits(),
        ),
    ]


def test_redacts_secrets_tokens_emails_and_windows_user_paths() -> None:
    raw = (
        r"Error with OPENAI_API_KEY=sk-1234567890abcdef1234 and "
        r"GEMINI_API_KEY=AIzaSyAbCdEfGhIjKlMnOpQrStUv and "
        r"HUB_AUTH_TOKEN=deadbeefcafebabe0123456789abcdef at "
        r"C:\Users\SecretPerson\AppData\Local\Temp\file.txt for user@example.com"
    )
    redacted = redact_sensitive_text(raw)
    assert "sk-1234567890" not in redacted
    assert "AIzaSyAbCdEf" not in redacted
    assert "deadbeefcafebabe" not in redacted
    assert "SecretPerson" not in redacted
    assert "user@example.com" not in redacted
    assert "%USERPROFILE%" in redacted


def test_explicit_provider_enablement_and_disclosure_before_first_use(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    client, service = connect_or_start_service(
        state_dir,
        adapter_factory=lambda: {"fake": FakeAdapter()},
        profiles=_profiles(),
        require_explicit_providers=True,
    )
    assert service is not None
    try:
        client.register_project(project_id="p1", name="P1", root_path=str(proj_dir), trusted=True)
        client.open_run(
            run_id="r1",
            project_id="p1",
            lead_profile_id="fake-lead",
            objective="Privacy check",
        )

        # Disclosure preview shows recipient, workspace, allowed context, and enabled=False
        preview = client.preview_provider_disclosure(
            project_id="p1",
            adapter_id="fake",
            allowed_context="Read-only repo excerpts",
        )
        assert preview["recipient"] == "fake"
        assert preview["enabled"] is False
        assert preview["allowed_context"] == "Read-only repo excerpts"

        # First use MUST fail closed before explicit provider enablement
        with pytest.raises(RpcError, match="not enabled"):
            client.consult(
                project_id="p1",
                run_id="r1",
                profile_id="fake-rev",
                task_name="review-1",
                prompt="Check code",
                idempotency_key="idem-unapproved",
            )

        # Explicitly enable provider for this project
        enabled = client.enable_project_provider(
            project_id="p1",
            adapter_id="fake",
            recipient_label="Fake Local Provider",
            allowed_context="Read-only repo excerpts",
        )
        assert enabled["enabled"] is True

        # Now consult succeeds
        ok = client.consult(
            project_id="p1",
            run_id="r1",
            profile_id="fake-rev",
            task_name="review-1",
            prompt="Check code",
            idempotency_key="idem-approved",
        )
        assert ok["created"] is True
    finally:
        client.close()
        service.stop()


def test_project_scoped_export_retention_and_deletion_with_preview(tmp_path: Path) -> None:
    db_path = tmp_path / "privacy.sqlite"
    root_a = tmp_path / "proj-a"
    root_b = tmp_path / "proj-b"
    root_a.mkdir()
    root_b.mkdir()
    profs = _profiles()

    with HubStore(db_path) as store:
        for pid, root in (("proj-a", root_a), ("proj-b", root_b)):
            store.register_project(project_id=pid, name=pid, canonical_root=str(root), trusted=True)
        for p in profs:
            store.upsert_profile(p)

        store.create_run(
            run_id="run-a",
            project_id="proj-a",
            config_revision=1,
            lead_profile_id="fake-lead",
            objective="Project A objective",
        )
        store.create_run(
            run_id="run-b",
            project_id="proj-b",
            config_revision=1,
            lead_profile_id="fake-lead",
            objective="Project B objective",
        )
        store.append_message(
            project_id="proj-a",
            run_id="run-a",
            assignment_id=None,
            attempt_id=None,
            author_role=Role.LEAD,
            author_profile_id="fake-lead",
            body=r"Token sk-9999999999abcdef9999 in C:\Users\Alice\repo\a.py",
        )
        store.set_project_retention("proj-a", retention_days=14)
        assert store.get_project_retention("proj-a") == 14

        exported = store.export_project_data("proj-a")
        assert exported["project"]["project_id"] == "proj-a"
        assert exported["retention_days"] == 14
        # Sensitive fields must be redacted in export
        dumped = str(exported)
        assert "sk-9999999999abcdef9999" not in dumped
        assert "Alice" not in dumped

        preview = store.preview_project_deletion("proj-a")
        assert preview["project_id"] == "proj-a"
        assert preview["counts"]["runs"] == 1
        assert preview["counts"]["messages"] == 1
        assert "cannot promise deletion of provider history" in preview["disclaimer"].lower()

        # Mismatched confirmation must fail
        with pytest.raises(ValueError, match="confirmation"):
            store.delete_project_data("proj-a", confirm_project_id="wrong-id")

        # Confirmed deletion removes proj-a while leaving proj-b intact
        store.delete_project_data("proj-a", confirm_project_id="proj-a")
        assert store.get_project("proj-a") is None
        assert store.get_run("proj-a", "run-a") is None
        assert store.get_project("proj-b") is not None
        assert store.get_run("proj-b", "run-b") is not None
