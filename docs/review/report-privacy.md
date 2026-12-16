# Redact exported reports without rewriting history

A report could expose contact details, token-like values or local profile paths
even though the project already had a redaction policy. A discussion creates
two representations of the same material: nested report data and Markdown.
Fixing only one would still leave the other visible to recipients.

## What changes

The [service's export_report handler](../../src/hub/service.py) assembles the
entire response, including optional discussion fields, then applies the
[existing recursive redactor](../../src/hub/privacy.py) to the returned values.
This preserves the original message, decision and discussion records for local
use. No data migration or new pattern list is involved.

## What to verify

[Export tests](../../tests/test_report_privacy.py) cover a run before discussion
and one with a consolidated report. Confirm the pre-discussion response still
omits discussion fields, matching strings are masked in both formats, and stored
records remain intact. Additional fake-adapter checks via the client and MCP
covered agreement, dissent, user decision and ordinary text, including repeated
exports and unchanged cached reports.

The policy matches known patterns in string values. It does not guarantee
anonymity, scrub arbitrary keys or change other API responses. Review an export
before sharing it.

## Reproduce the focused check

5 tests passed on `d46e5d6` (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.
The standalone branch needs the cache parent before pytest starts.

```powershell
uv sync --frozen --offline
New-Item -ItemType Directory -Force .pytest_cache | Out-Null
uv run --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_report_privacy.py tests/test_privacy.py
```
