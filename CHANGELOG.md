# Changelog

## Unreleased — factcheck-hardening

### Fixed
- Fact-check path matching no longer accepts bare suffixes: a finding's file must match a diff file exactly (after
  stripping `./`, `/` and `a/`/`b/`) or end on a whole path segment. `d.py`, `py` and `x/app/upload.py` no longer
  "match" `app/upload.py`. Line verification uses the same resolution.
- Renames are matched under both the old and the new name; deleted files (`+++ /dev/null`) are verified against the
  old-side hunk ranges, and pure-deletion hunks no longer create an empty range.
- `review.review()` now runs `check()` on the model's findings (the README already said it did; the CLI previously
  printed unchecked findings). The result gains a `dropped` count.
- `proctor pr` checks the HTTP status of the diff fetch, so a GitHub error page is never reviewed as a diff.
- Removed backslash escapes from f-string expressions, which were a SyntaxError before Python 3.12. Minimum is now
  Python 3.10.

### Added
- Secret redaction before the diff (and PR title/description) is sent: private-key blocks, AWS key ids, GitHub
  tokens, Slack tokens, `sk-` keys, GitLab `glpat-` tokens, Google `AIza` keys, JWTs, `Bearer` tokens, passwords in
  `scheme://user:pass@host` URLs and `api_key`/`secret`/`token`/`password` assignments become `[REDACTED]`. The
  result carries a `redactions` count and the CLI prints it.
- Truncation is visible: `MAX_DIFF` is now 24,000 bytes cut on a line boundary; the result carries `truncated`,
  `reviewed_bytes` and `diff_bytes`; the CLI prints a `WARNING: diff truncated` line; the summary starts with
  "Partial review"; and an `approve` verdict on a truncated diff is lowered to `comment`.
- The model endpoint must be `https://` unless the host is `localhost`, `127.0.0.1` or `::1`;
  `MENTOR_ALLOW_INSECURE_HTTP=1` opts in to plain http elsewhere.
- `--fail-on {high,medium,low}`: exit 1 if any fact-checked finding is at or above that severity. Default unchanged
  (exit 0 on any successful review).
- `tests/test_review.py`, `.github/workflows/ci.yml` (pytest on Python 3.10 and 3.12), and
  `examples/proctor-review.yml`, a PR-review workflow for other repos to copy.

### Removed
- `VERDICT_EVENT`, which nothing used.
