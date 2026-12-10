"""proctor — AI code review engine.

Reads a git diff and says what is wrong with it, in a shape a person can act on. It never edits, commits, pushes,
merges or approves anything — it only reports. The one place it can be wrong is by naming a file or line that is not
in the diff, so every finding is fact-checked against the diff before it is trusted (`check()`): a finding that names
a file not in the diff is dropped, and a line outside the file's hunks is cleared.

Standalone: no database, no warden config. Point it at any OpenAI-compatible endpoint with environment variables:
    MENTOR_URL / OPENROUTER_URL         endpoint base (default https://openrouter.ai/api/v1)
    MENTOR_MODEL                        model (default qwen/qwen3.7-flash)
    MENTOR_API_KEY / OPENROUTER_API_KEY the API key
    MENTOR_ALLOW_INSECURE_HTTP=1        allow a plain-http endpoint that is not localhost (off by default)

Before anything leaves the machine, likely secrets in the diff (and PR title/body) are replaced with `[REDACTED]`
(`redact()`), and the diff is cut to MAX_DIFF bytes. A cut review is flagged `truncated` and can never come back as a
clean "approve" (see `review()`).
"""
import json
import os
import re
from urllib.parse import urlsplit

SYSTEM = """You are proctor, a careful code reviewer for a small homelab/side-business estate.
You are given a git diff, and (usually) the pull request title and description for context. Review the DIFF ONLY for
things that would actually cause harm or surprise: security holes (injection, secrets in code or logs, unsafe
shell/docker/path handling, broken authz), silent data loss, a regression, or a mistake the author clearly did not
intend. Ignore style, naming and nitpicks unless they hide a bug. Say nothing that is not visible in the diff, and
name files exactly as they appear in the diff. If the diff is truncated, review only what you can see.

Reply with JSON only, no markdown fences, no commentary outside the JSON:
{"verdict": "approve" | "comment" | "changes",
 "summary": "one or two sentences",
 "findings": [{"severity": "high" | "med" | "low", "file": "path", "line": 0,
               "title": "short title", "why": "what is wrong and why it matters"}]}
"changes" = must not merge as-is; "comment" = worth fixing, not blocking; "approve" = nothing worth reporting.
A file or line you cannot determine may be empty / 0."""

MAX_DIFF = 24000  # bytes (UTF-8) of diff sent to the model
BULLET = "\u2022"  # kept out of f-string expressions: backslashes there are a SyntaxError before Python 3.12
SEV_ICON = {"high": "\U0001F534", "med": "\U0001F7E0", "low": "\U0001F7E1"}
SEV_RANK = {"low": 1, "med": 2, "medium": 2, "high": 3}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
REDACTED = "[REDACTED]"

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|(?:\n[+\- ]?[A-Za-z0-9+/=]+)*)", re.S)
_SECRET_PATTERNS = [
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                       # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),                       # GitHub classic tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"),                        # GitHub fine-grained PAT
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),                       # Slack
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),                               # OpenAI / OpenRouter style
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),                            # GitLab PAT
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),                               # Google API key
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT
]
# Patterns whose first group is context to keep and second group is the secret to replace.
_VALUE_PATTERNS = [
    re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{16,})"),              # Authorization: Bearer <token>
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]+:)([^\s@/'\"{}$<>]{4,})(?=@)"),  # scheme://user:pass@host (not {pw}/$PW templates)
]
# key = value / key: value where the key name says it is a secret; only the value is replaced, so the reviewer can
# still see (and report) that a secret was hard-coded. The value must end at a quote, space, , ; or end of line, so
# code like `token = request.headers.get(...)` is left alone.
_GENERIC_SECRET = re.compile(
    r"(?i)(\b[\w-]*(?:api[_-]?key|apikey|secret|token|passw(?:or)?d|pwd)[\w-]*[\"']?\s*[:=]\s*[\"'`]?)"
    r"([^\s\"'`,;()\[\]{}<>]{12,})(?=[\"'`\s,;]|$)", re.M)


def redact(text):
    """Replace likely secrets with [REDACTED]. Returns (text, count). Line count is preserved, so hunk line numbers
    still line up for the model."""
    n = 0

    def _key_block(m):
        nonlocal n
        n += 1
        out = []
        for i, ln in enumerate(m.group(0).split("\n")):
            prefix = ln[:1] if i and ln[:1] in "+- " else ""
            out.append(prefix + REDACTED)
        return "\n".join(out)

    def _whole(m):
        nonlocal n
        n += 1
        return REDACTED

    def _value(m):
        nonlocal n
        n += 1
        return m.group(1) + REDACTED

    text = _PRIVATE_KEY.sub(_key_block, text or "")
    for pat in _SECRET_PATTERNS:
        text = pat.sub(_whole, text)
    for pat in _VALUE_PATTERNS:
        text = pat.sub(_value, text)
    text = _GENERIC_SECRET.sub(_value, text)
    return text, n


def check_url(url):
    """Refuse a model endpoint that would send the diff and API key in clear text."""
    parts = urlsplit(url or "")
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if scheme == "https" and host:
        return url
    if scheme == "http" and host:
        if host in LOCAL_HOSTS or os.environ.get("MENTOR_ALLOW_INSECURE_HTTP") == "1":
            return url
        raise ValueError(f"refusing plain-http model endpoint {host!r}: the diff and API key would travel unencrypted. "
                         "Use https, a localhost endpoint, or set MENTOR_ALLOW_INSECURE_HTTP=1 to accept the risk.")
    raise ValueError(f"model endpoint must be an https:// URL (got {url!r})")


def truncate(diff, limit=None):
    """Cut the diff to `limit` UTF-8 bytes, backing up to the last whole line. Returns (text, reviewed, total)."""
    limit = MAX_DIFF if limit is None else limit
    raw = (diff or "").encode("utf-8")
    if len(raw) <= limit:
        return diff or "", len(raw), len(raw)
    cut = raw[:limit]
    nl = cut.rfind(b"\n")
    if nl > 0:
        cut = cut[:nl + 1]
    text = cut.decode("utf-8", errors="ignore")
    return text, len(text.encode("utf-8")), len(raw)


def _cfg():
    url = os.environ.get("MENTOR_URL") or os.environ.get("OPENROUTER_URL") or "https://openrouter.ai/api/v1"
    model = os.environ.get("MENTOR_MODEL") or "qwen/qwen3.7-flash"
    key = os.environ.get("MENTOR_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or ""
    return url.rstrip("/") + "/chat/completions", model, key


def _parse(text):
    text = re.sub(r"```(?:json)?", "", text).strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in model output: " + text[:120])
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                text = text[start:i + 1]
                break
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        fixed = re.sub(r",\s*([}\]])", r"\1", text).replace("\u201c", '"').replace("\u201d", '"')
        return json.loads(fixed)


def _diff_map(diff):
    """Files named in the diff and, per file, the line ranges its hunks cover.

    A rename/copy (`diff --git a/old b/new`) records both names, so a finding naming either is in the diff; the
    ranges live under the new name and `aliases` maps old -> new. A deleted file (`+++ /dev/null`) is recorded under
    its old name and its ranges are the old-side ranges, since the new side has no lines."""
    files, ranges, aliases, cur, deleted = set(), {}, {}, None, False
    for line in diff.splitlines():
        m = re.match(r"^diff --git a/(\S+) b/(\S+)", line)
        if m:
            old, cur, deleted = m.group(1), m.group(2), False
            files.update((old, cur))
            if old != cur:
                aliases[old] = cur
            continue
        if line.startswith("+++ /dev/null"):
            deleted = True
            continue
        m = re.match(r"^\+\+\+ b/(\S+)", line)
        if m:
            cur, deleted = m.group(1), False
            files.add(cur)
            continue
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if m and cur:
            if deleted:
                start, n = int(m.group(1)), int(m.group(2) or 1)
            else:
                start, n = int(m.group(3)), int(m.group(4) or 1)
            if n > 0:  # a pure-deletion hunk (+N,0) covers no new-side line
                ranges.setdefault(cur, []).append((start, start + n - 1))
    return files, ranges, aliases


def _norm(path):
    p = (path or "").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _resolve(path, files):
    """The diff files `path` names: an exact match after normalising (leading ./ and /, then an a/ or b/ prefix),
    else every file that ends with it on a whole path-segment boundary. `d.py`, `py` or `x/app/upload.py` do not
    name `app/upload.py`; `upload.py` and `b/app/upload.py` do."""
    p = _norm(path)
    if not p:
        return []
    cands = [p]
    stripped = re.sub(r"^[ab]/", "", p)
    if stripped and stripped != p:
        cands.append(stripped)
    for c in cands:
        if c in files:
            return [c]
    for c in cands:
        hits = sorted(f for f in files if f.endswith("/" + c))
        if hits:
            return hits
    return []


def _matches(path, files):
    return bool(_resolve(path, files))


def check(diff, findings):
    files, ranges, aliases = _diff_map(diff)
    kept, dropped = [], 0
    for f in findings:
        path = f.get("file") or ""
        hits = _resolve(path, files) if path else []
        if path and not hits:
            dropped += 1
            continue
        line = f.get("line") or 0
        if hits and line:
            rs = [rng for h in hits for rng in ranges.get(aliases.get(h, h), [])]
            if rs and not any(s <= line <= e for s, e in rs):
                f["line"] = 0
                f["line_unverified"] = True
        kept.append(f)
    return kept, dropped


def severity_at_least(findings, threshold):
    """True if any finding is at or above `threshold` (high / medium / med / low). Unknown severities count as low."""
    need = SEV_RANK[threshold]
    return any(SEV_RANK.get(str(f.get("severity") or "").lower(), 1) >= need for f in findings)


def render_body(verdict, summary, findings):
    sev = SEV_ICON
    lines = ["_proctor \u00b7 AI code review (advisory)_", ""]
    if summary:
        lines += [summary.strip(), ""]
    for f in findings:
        loc = f.get("file") or "?"
        if f.get("line"):
            loc += f":{f['line']}"
        lines.append(f"- {sev.get(f.get('severity'), BULLET)} **`{loc}`** \u2014 {f.get('title', '')}: {f.get('why', '')}")
    return "\n".join(lines)


def review(diff, title="", body="", url=None, model=None, key=None):
    """Review `diff` with the model and fact-check the findings against what the model was shown.

    Result keys: verdict, summary, findings (checked), dropped (findings naming files not in the diff), model,
    redactions (count of likely secrets replaced before sending), truncated, reviewed_bytes, diff_bytes.

    When the diff is longer than MAX_DIFF the model sees only the first MAX_DIFF bytes: `truncated` is True, the
    summary is prefixed with a "Partial review" note, and an "approve" is downgraded to "comment", because nothing
    can be said about the part that was not read."""
    import requests
    url = check_url(url or _cfg()[0])
    model = model or _cfg()[1]
    key = key if key is not None else _cfg()[2]
    diff, n_diff = redact(diff or "")
    title, n_title = redact(title or "")
    body, n_body = redact((body or "")[:2000])
    sent, reviewed, total = truncate(diff)
    truncated = reviewed < total
    ctx = []
    if title:
        ctx.append(f"PR title: {title}")
    if body:
        ctx.append(f"PR description: {body}")
    text = ("\n".join(ctx) + "\n\n" if ctx else "") + sent
    if truncated:
        text += f"\n[diff truncated: only the first {reviewed} of {total} bytes are shown]\n"
    r = requests.post(url, timeout=120,
                      headers={"Authorization": "Bearer " + key} if key else {},
                      json={"model": model, "temperature": 0.1, "max_tokens": 2000,
                            "reasoning": {"enabled": False},
                            "messages": [{"role": "system", "content": SYSTEM},
                                         {"role": "user", "content": text}]})
    r.raise_for_status()
    out = (r.json()["choices"][0].get("message") or {}).get("content") or ""
    out = re.sub(r"(?s)<think>.*?</think>", "", out).strip()
    d = _parse(out)
    d.setdefault("verdict", "comment")
    d.setdefault("summary", "")
    d.setdefault("findings", [])
    if not isinstance(d["findings"], list):
        d["findings"] = []
    d["findings"], d["dropped"] = check(sent, [f for f in d["findings"] if isinstance(f, dict)])
    d["model"] = model
    d["redactions"] = n_diff + n_title + n_body
    d["truncated"] = truncated
    d["reviewed_bytes"] = reviewed
    d["diff_bytes"] = total
    if truncated:
        note = (f"Partial review: the diff is {total} bytes and only the first {reviewed} were reviewed; "
                "the rest was not looked at.")
        if d["verdict"] == "approve":
            d["verdict"] = "comment"
            note += " Verdict lowered from approve to comment."
        d["summary"] = (note + " " + str(d["summary"] or "")).strip()
    return d
