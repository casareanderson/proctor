"""Tests for review.py and the proctor CLI. No network: every HTTP call is faked."""
import importlib.machinery
import importlib.util
import json
import os
import sys

import pytest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import review  # noqa: E402


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("proctor_cli", os.path.join(ROOT, "proctor"))
    spec = importlib.util.spec_from_loader("proctor_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


DIFF = """diff --git a/app/upload.py b/app/upload.py
index 1111111..2222222 100644
--- a/app/upload.py
+++ b/app/upload.py
@@ -10,3 +10,5 @@ def save(filename):
     path = os.path.join(UPLOADS, filename)
+    subprocess.run(f"mv {filename} {path}", shell=True)
+    return path
"""

RENAME_DIFF = """diff --git a/old/name.py b/new/name.py
similarity index 90%
rename from old/name.py
rename to new/name.py
index 1111111..2222222 100644
--- a/old/name.py
+++ b/new/name.py
@@ -1,3 +1,4 @@
 import os
+import subprocess
"""

DELETE_DIFF = """diff --git a/gone/legacy.py b/gone/legacy.py
deleted file mode 100644
index 1111111..0000000
--- a/gone/legacy.py
+++ /dev/null
@@ -1,5 +0,0 @@
-def a():
-    pass
-
-def b():
-    pass
"""


class FakeResp:
    def __init__(self, payload=None, status=200, text=""):
        self._payload = payload
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


def model_reply(obj):
    return FakeResp({"choices": [{"message": {"content": json.dumps(obj)}}]})


@pytest.fixture
def fake_post(monkeypatch):
    """Capture the outgoing model request; reply with whatever `calls.reply` is set to."""
    class Calls(list):
        pass

    calls = Calls()

    class Box:
        reply = {"verdict": "approve", "summary": "fine", "findings": []}

    def post(url, **kw):
        calls.append({"url": url, **kw})
        return model_reply(Box.reply)

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.delenv("MENTOR_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_URL", raising=False)
    monkeypatch.delenv("MENTOR_ALLOW_INSECURE_HTTP", raising=False)
    calls.box = Box
    return calls


# ---------------------------------------------------------------- fact-check path matching

@pytest.mark.parametrize("path", ["d.py", "py", "x/app/upload.py", "pp/upload.py", "load.py", "app", "/", ""])
def test_suffix_false_positives_rejected(path):
    files, _, _ = review._diff_map(DIFF)
    assert not review._matches(path, files)


@pytest.mark.parametrize("path", ["app/upload.py", "a/app/upload.py", "b/app/upload.py", "./app/upload.py",
                                  "/app/upload.py", " app/upload.py ", "upload.py"])
def test_true_matches_kept(path):
    files, _, _ = review._diff_map(DIFF)
    assert review._matches(path, files)


def test_check_drops_made_up_paths_and_verifies_lines():
    findings = [
        {"severity": "high", "file": "app/upload.py", "line": 11, "title": "shell"},
        {"severity": "low", "file": "x/app/upload.py", "line": 11, "title": "fake"},
        {"severity": "low", "file": "d.py", "line": 1, "title": "fake"},
        {"severity": "med", "file": "upload.py", "line": 99, "title": "bad line"},
    ]
    kept, dropped = review.check(DIFF, findings)
    assert dropped == 2
    assert [f["title"] for f in kept] == ["shell", "bad line"]
    assert kept[0]["line"] == 11 and "line_unverified" not in kept[0]
    assert kept[1]["line"] == 0 and kept[1]["line_unverified"] is True


def test_rename_accepts_old_and_new_names():
    kept, dropped = review.check(RENAME_DIFF, [
        {"file": "new/name.py", "line": 2, "title": "new"},
        {"file": "old/name.py", "line": 2, "title": "old"},
        {"file": "old/name.py", "line": 50, "title": "old, bad line"},
        {"file": "other/name.py", "line": 1, "title": "not in diff"},
    ])
    assert dropped == 1
    assert [f["title"] for f in kept] == ["new", "old", "old, bad line"]
    assert kept[0]["line"] == 2 and kept[1]["line"] == 2
    assert kept[2]["line_unverified"] is True


def test_dev_null_deletion_uses_old_side():
    files, ranges, _ = review._diff_map(DELETE_DIFF)
    assert files == {"gone/legacy.py"}
    assert "dev/null" not in files and "/dev/null" not in files
    assert ranges["gone/legacy.py"] == [(1, 5)]
    kept, dropped = review.check(DELETE_DIFF, [
        {"file": "gone/legacy.py", "line": 4, "title": "ok"},
        {"file": "gone/legacy.py", "line": 40, "title": "bad line"},
        {"file": "/dev/null", "line": 1, "title": "dev null"},
    ])
    assert dropped == 1
    assert kept[0]["line"] == 4 and kept[1]["line_unverified"] is True


# ---------------------------------------------------------------- truncation

def test_truncation_flags_warns_and_never_approves(fake_post, monkeypatch):
    monkeypatch.setattr(review, "MAX_DIFF", 200)
    big = DIFF + "".join(f"+line {i}\n" for i in range(200))
    d = review.review(big, url="https://example.test/v1", key="k")
    assert d["truncated"] is True
    assert d["diff_bytes"] == len(big.encode())
    assert 0 < d["reviewed_bytes"] <= 200
    assert d["verdict"] == "comment"
    assert d["summary"].startswith("Partial review")
    assert "lowered from approve" in d["summary"]
    sent = fake_post[0]["json"]["messages"][1]["content"]
    assert "[diff truncated" in sent
    out = _load_cli().render(d)
    assert "WARNING: diff truncated" in out and "partial review" in out


def test_truncation_keeps_changes_verdict(fake_post, monkeypatch):
    monkeypatch.setattr(review, "MAX_DIFF", 200)
    fake_post.box.reply = {"verdict": "changes", "summary": "bad", "findings": []}
    d = review.review(DIFF * 10, url="https://example.test/v1", key="k")
    assert d["verdict"] == "changes" and d["truncated"] is True and "Partial review" in d["summary"]


def test_small_diff_not_truncated(fake_post):
    d = review.review(DIFF, url="https://example.test/v1", key="k")
    assert d["truncated"] is False and d["verdict"] == "approve"
    assert d["reviewed_bytes"] == d["diff_bytes"] == len(DIFF.encode())
    assert "WARNING" not in _load_cli().render(d)


def test_truncate_cuts_on_line_and_utf8_boundary():
    text, reviewed, total = review.truncate("ab\n" + "é" * 50 + "\n", limit=10)
    assert text == "ab\n" and reviewed == 3 and total > 10


# ---------------------------------------------------------------- redaction

SECRETS = {
    "aws": "AKIAABCDEFGHIJKLMNOP",
    "ghp": "ghp_" + "a1B2c3D4e5" * 4,
    "pat": "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
    "slack": "xoxb-123456789012-abcdefghijkl",
    "openai": "sk-proj-abcdefghijklmnopqrstuvwxyz012345",
    "generic": "hunter2hunter2hunter2",
    "keybody": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7",
}

SECRET_DIFF = f"""diff --git a/cfg/settings.py b/cfg/settings.py
--- a/cfg/settings.py
+++ b/cfg/settings.py
@@ -1,2 +1,12 @@
+AWS_KEY = "{SECRETS['aws']}"
+GH = "{SECRETS['ghp']}"
+PAT = '{SECRETS['pat']}'
+SLACK = {SECRETS['slack']}
+OPENAI = "{SECRETS['openai']}"
+db_password: {SECRETS['generic']}
+KEY = '''-----BEGIN RSA PRIVATE KEY-----
+{SECRETS['keybody']}
+-----END RSA PRIVATE KEY-----'''
+token = request.headers.get("Authorization")
"""


def test_redact_patterns():
    out, n = review.redact(SECRET_DIFF)
    for v in SECRETS.values():
        assert v not in out
    assert n == 7
    assert out.count("\n") == SECRET_DIFF.count("\n")  # line numbers still line up
    assert "db_password: [REDACTED]" in out  # the key name stays, so the reviewer can still flag it
    assert 'token = request.headers.get("Authorization")' in out  # code is not a secret


def test_redact_leaves_ordinary_code_alone():
    code = "+def get_token(self):\n+    password = os.environ['DB_PASSWORD']\n+    api = Client(url)\n"
    out, n = review.redact(code)
    assert out == code and n == 0


MORE_SECRETS = {
    "bearer": ("+    -H 'Authorization: Bearer FAKEfakeFAKEfake0123456789'", "FAKEfakeFAKEfake0123456789"),
    "url": ("+DB_URL=postgres://app:FAKEpassFAKE@db.example.test/app", "FAKEpassFAKE"),
    "jwt": ("+JWT eyJmYWtlIjoiZmFrZSJ9.eyJmYWtlIjoiZmFrZSJ9.ZmFrZWZha2VmYWtl", "ZmFrZWZha2VmYWtl"),
    "google": ("+GKEY AIza" + "FAKE" * 8 + "abc", "AIza" + "FAKE" * 8 + "abc"),
    "gitlab": ("+GL glpat-" + "FAKE" * 5, "glpat-" + "FAKE" * 5),
}


@pytest.mark.parametrize("name", sorted(MORE_SECRETS))
def test_redact_more_formats(name):
    line, secret = MORE_SECRETS[name]
    out, n = review.redact(line)
    assert secret not in out and n == 1 and "[REDACTED]" in out


def test_redact_keeps_code_that_builds_auth():
    code = '+hdr = {"Authorization": "Bearer " + key}\n+url = f"https://{user}:{pw}@host/"\n+u = "https://example.test/x@y"\n'
    out, n = review.redact(code)
    assert out == code and n == 0


def test_secrets_never_reach_the_request_body(fake_post):
    d = review.review(SECRET_DIFF, title="adds " + SECRETS["aws"], url="https://example.test/v1", key="k")
    raw = json.dumps(fake_post[0]["json"])
    for v in SECRETS.values():
        assert v not in raw
    assert "[REDACTED]" in raw
    assert d["redactions"] == 8
    assert "8 likely secret(s)" in _load_cli().render(d)


# ---------------------------------------------------------------- https requirement

@pytest.mark.parametrize("url", ["https://openrouter.ai/api/v1", "http://localhost:11434/v1",
                                 "http://127.0.0.1:8080/v1", "http://[::1]:11434/v1"])
def test_endpoint_allowed(url):
    assert review.check_url(url) == url


@pytest.mark.parametrize("url", ["http://192.0.2.50:11434/v1", "http://openrouter.ai/api/v1",
                                 "ftp://example.test", "openrouter.ai/api/v1", "http://localhost.evil.test/v1"])
def test_endpoint_refused(url, monkeypatch):
    monkeypatch.delenv("MENTOR_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(ValueError):
        review.check_url(url)


def test_plain_http_opt_in(monkeypatch):
    monkeypatch.setenv("MENTOR_ALLOW_INSECURE_HTTP", "1")
    assert review.check_url("http://192.0.2.50:11434/v1")
    with pytest.raises(ValueError):
        review.check_url("ftp://example.test")


def test_review_refuses_http_before_sending(fake_post, monkeypatch):
    monkeypatch.setenv("MENTOR_URL", "http://192.0.2.50:11434/v1")
    with pytest.raises(ValueError, match="https"):
        review.review(DIFF, key="k")
    assert fake_post == []


# ---------------------------------------------------------------- review() integrates the fact-check

def test_review_fact_checks_findings(fake_post):
    fake_post.box.reply = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "high", "file": "app/upload.py", "line": 11, "title": "real"},
        {"severity": "high", "file": "x/app/upload.py", "line": 11, "title": "invented"},
    ]}
    d = review.review(DIFF, url="https://example.test/v1", key="k")
    assert [f["title"] for f in d["findings"]] == ["real"] and d["dropped"] == 1


# ---------------------------------------------------------------- CLI: --fail-on, raise_for_status

def _run_cli(monkeypatch, capsys, argv, stdin=DIFF):
    import io
    cli = _load_cli()
    monkeypatch.setattr(sys, "argv", ["proctor"] + argv)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rc = cli.main()
    return rc, capsys.readouterr()


FINDING_MED = {"verdict": "comment", "summary": "s",
               "findings": [{"severity": "med", "file": "app/upload.py", "line": 11, "title": "t", "why": "w"}]}


@pytest.mark.parametrize("argv,expected", [
    (["diff", "-"], 0),
    (["diff", "-", "--fail-on", "high"], 0),
    (["diff", "-", "--fail-on", "medium"], 1),
    (["--fail-on=low", "diff", "-"], 1),
])
def test_fail_on_exit_codes(fake_post, monkeypatch, capsys, argv, expected):
    monkeypatch.setenv("MENTOR_URL", "https://example.test/v1")
    fake_post.box.reply = FINDING_MED
    rc, out = _run_cli(monkeypatch, capsys, argv)
    assert rc == expected
    assert "[app/upload.py:11]" in out.out


def test_fail_on_ignores_dropped_findings(fake_post, monkeypatch, capsys):
    monkeypatch.setenv("MENTOR_URL", "https://example.test/v1")
    fake_post.box.reply = {"verdict": "changes", "summary": "s",
                           "findings": [{"severity": "high", "file": "d.py", "line": 1, "title": "invented"}]}
    rc, _ = _run_cli(monkeypatch, capsys, ["diff", "-", "--fail-on", "high"])
    assert rc == 0


@pytest.mark.parametrize("argv", [["diff", "-", "--fail-on", "critical"], ["diff", "-", "--fail-on"]])
def test_fail_on_bad_value(fake_post, monkeypatch, capsys, argv):
    rc, out = _run_cli(monkeypatch, capsys, argv)
    assert rc == 2 and "--fail-on expects" in out.out
    assert fake_post == []


def test_pr_diff_fetch_error_is_not_reviewed(fake_post, monkeypatch, capsys):
    monkeypatch.setenv("MENTOR_URL", "https://example.test/v1")
    gets = []

    def get(url, headers=None, timeout=None):
        gets.append(headers["Accept"])
        if headers["Accept"] == "application/vnd.github.diff":
            return FakeResp(status=502, text="<html>Bad gateway</html>")
        return FakeResp({"title": "t"})

    monkeypatch.setattr(requests, "get", get)
    rc, out = _run_cli(monkeypatch, capsys, ["pr", "owner/repo#5"])
    assert rc == 1
    assert "HTTPError" in out.out
    assert len(gets) == 2
    assert fake_post == []  # the error page never reached the model


def test_pr_happy_path(fake_post, monkeypatch, capsys):
    monkeypatch.setenv("MENTOR_URL", "https://example.test/v1")

    def get(url, headers=None, timeout=None):
        if headers["Accept"] == "application/vnd.github.diff":
            return FakeResp(text=DIFF)
        return FakeResp({"title": "Add upload"})

    monkeypatch.setattr(requests, "get", get)
    rc, out = _run_cli(monkeypatch, capsys, ["pr", "owner/repo#5"])
    assert rc == 0 and "proctor — approve" in out.out
    assert "PR title: Add upload" in fake_post[0]["json"]["messages"][1]["content"]

