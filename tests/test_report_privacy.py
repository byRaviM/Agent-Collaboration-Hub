"""Report export applies the project privacy policy to every representation."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hub.privacy import _EMAIL_CANDIDATE, redact_sensitive_text
from hub.service import HubClient, HubService, connect_or_start_service
from tests.fakes.adapter import FakeAdapter, FakeTurnSpec


@pytest.fixture
def run(tmp_path: Path) -> Iterator[tuple[HubClient, HubService, FakeAdapter]]:
    project = tmp_path / "project"
    project.mkdir()
    fake = FakeAdapter()
    client, service = connect_or_start_service(
        tmp_path / "state", adapter_factory=lambda: {"fake": fake}
    )
    assert service is not None
    try:
        client.register_project(
            project_id="p", name="Project", root_path=str(project), trusted=True
        )
        client.open_run(
            project_id="p",
            run_id="r",
            lead_profile_id="fake-lead",
            objective="Notify lead@example.test",
        )
        yield client, service, fake
    finally:
        client.close()
        service.stop()


def test_export_before_discussion_redacts_without_rewriting_history(run) -> None:
    client, service, _ = run
    body = r"See C:\Users\ExampleUser\project\notes.txt"
    client.reply(project_id="p", run_id="r", body=body)
    decision = service.store.record_decision(
        project_id="p",
        run_id="r",
        decision_id="d",
        author_profile_id="fake-lead",
        title="Contact owner@example.test",
        rationale="Replace HUB_AUTH_TOKEN=dummytestvalue",
    )

    exported = client.export_report(project_id="p", run_id="r")

    assert exported["objective"] == "Notify <REDACTED_EMAIL>"
    assert exported["messages"][0]["body"] == r"See %USERPROFILE%\project\notes.txt"
    assert exported["decisions"] == [
        {"title": "Contact <REDACTED_EMAIL>", "rationale": "Replace HUB_AUTH_TOKEN=<REDACTED>"}
    ]
    assert "consolidated_report" not in exported
    assert "markdown" not in exported
    assert service.store.get_run("p", "r").objective == "Notify lead@example.test"
    assert service.store.list_messages("p", "r")[0].body == body
    assert service.store.list_decisions("p", "r") == [decision]


def test_export_redacts_both_consolidated_report_and_markdown(run) -> None:
    client, _, fake = run
    fake.queue_outcome("review-rev-1", FakeTurnSpec(answer="AGREED: Tell dev@example.test"))
    fake.queue_outcome(
        "review-lead-final", FakeTurnSpec(answer="RECOMMENDATION: Replace sk-dummyvalue123")
    )
    client.run_discussion(
        project_id="p",
        run_id="r",
        reviewer_profile_id="fake-reviewer",
        task_name="review",
        objective="Review the release",
        constraints=[],
        max_rounds=2,
        attempt_prefix="review",
    )

    exported = client.export_report(project_id="p", run_id="r")

    report = exported["consolidated_report"]
    assert report["stop_reason"] == "agreed"
    assert report["exchanges"][0]["body"] == "AGREED: Tell <REDACTED_EMAIL>"
    assert report["recommendation"] == "Replace <REDACTED_KEY>"
    assert "Tell <REDACTED_EMAIL>" in exported["markdown"]
    assert "Replace <REDACTED_KEY>" in exported["markdown"]
    assert "dev@example.test" not in str(exported)
    assert "sk-dummyvalue123" not in str(exported)


def test_email_scanner_consumes_long_nonmatches_without_retrying_suffixes() -> None:
    # Assert scan spans, not wall time: slow or busy machines give the same result.
    word = "GeneratedRecord0" * 5000
    text = f"{word}@localhost {word} contact@example.test"
    matches = list(_EMAIL_CANDIDATE.finditer(text))
    assert [m[0] for m in matches] == [word, "localhost", word, "contact@example.test"]
    assert redact_sensitive_text(text) == f"{word}@localhost {word} <REDACTED_EMAIL>"


def test_export_preserves_long_text_and_masks_long_and_adjacent_addresses(run) -> None:
    client, service, _ = run
    word = "GeneratedRecord0" * 5000
    body = f"{word} ({word}+tag@sub.example.test) a@sample.test+tag@next.test"
    client.reply(project_id="p", run_id="r", body=body)

    exported = client.export_report(project_id="p", run_id="r")

    assert exported["messages"][0]["body"] == (
        f"{word} (<REDACTED_EMAIL>) <REDACTED_EMAIL><REDACTED_EMAIL>"
    )
    assert service.store.list_messages("p", "r")[0].body == body
