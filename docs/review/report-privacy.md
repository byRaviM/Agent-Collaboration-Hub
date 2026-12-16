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

## Follow-up: keep long exports responsive

The original email expression retried every suffix of an uninterrupted word
when no domain matched. Doubling that word roughly quadrupled export time.
The scanner now consumes each candidate as a whole, replaces it only when a
matching domain is present and skips the scan for strings without an at-sign.
This retains the previous masking rules even for adjacent addresses. Only
checking the preceding character could miss a second address after a match.

The regression tests check scanner spans rather than using fragile timing
thresholds. They also export long matching and nonmatching text through the
local client and verify the original message remains intact.

To spot-check performance, time only the client export of a fresh run with
one synthetic message per size: 10k, 20k, 40k and 80k unbroken alphanumeric
characters followed by a space and a sample address. Check the full word
survives and the address is masked. On one Windows Python 3.13 system, the
80k case went from about 5.86 seconds (one baseline run) to 5.35 milliseconds
(median of seven fixed runs). These are illustrative, not test thresholds.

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

7 tests passed after the export scaling fix (Windows, Python 3.13, no live providers).
Run in a fresh worktree from the repo root with the locked dependencies cached.

```powershell
uv sync --frozen --offline
uv run --offline --no-sync pytest -m "not live" --ignore=tests/live -q tests/test_report_privacy.py tests/test_privacy.py
```
