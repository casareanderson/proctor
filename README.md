# proctor

**A standalone AI code reviewer you run from a terminal: point it at a git diff and it reports what is wrong, with every finding fact-checked against the diff.**

![proctor --help on Python 3.12, terminal capture, 2026-11-09](docs/screenshot-cli.png)

It only reports. It never edits, commits, pushes, merges or approves anything — a human still merges. `proctor` is the standalone review engine that was extracted from [warden](https://github.com/casareanderson/warden)'s PR reviewer.

![Licence: AGPL-3.0](https://img.shields.io/badge/licence-AGPL--3.0-blue) [![Buy Me a Coffee](https://raw.githubusercontent.com/casareanderson/.github/main/badges/bmc-yellow.svg)](https://buymeacoffee.com/iamc_tech)

## What it does

- Reviews a git diff from stdin or a patch file, or fetches a GitHub PR by `owner/repo#N` and reviews it (`proctor` CLI, `diff` and `pr` commands).
- Returns one verdict — `approve`, `comment` or `changes` — with findings that each carry a severity, file, line, title and why.
- Fact-checks every finding against the diff before printing: a finding that names a file not in the diff is dropped, and a line outside that file's hunks is cleared and marked `line_unverified` (`review.check`). A path must match a diff file exactly (after stripping `./`, `/` and `a/`/`b/`) or end on a whole path segment (`upload.py` names `app/upload.py`; `d.py` and `x/app/upload.py` do not). Renamed files match under either name; deleted files (`+++ /dev/null`) under their old name.
- Redacts likely secrets before anything leaves the machine: private-key blocks, AWS access key ids, GitHub tokens (`ghp_`…, `github_pat_`…), Slack `xox*-` tokens, `sk-…` API keys, GitLab `glpat-` tokens, Google `AIza…` keys, JWTs, `Bearer` tokens, the password in `scheme://user:pass@host` URLs, and `api_key`/`secret`/`token`/`password = <12+ chars>` values become `[REDACTED]`. The count (never the values) is printed.
- Says when it only read part of the diff: past 24,000 bytes the diff is cut, the result is flagged `truncated` with the byte counts, a `WARNING: diff truncated` line is printed, and the verdict can never be a clean `approve` (see Status).
- Can gate CI with `--fail-on high|medium|low` (off by default).
- Works with any OpenAI-compatible endpoint — OpenRouter, a local Ollama, anything — configured with three environment variables.
- Reviews the diff only, for things that cause harm or surprise: injection, secrets in code or logs, unsafe shell/docker/path handling, broken authz, silent data loss, regressions and clear mistakes. Style and nitpicks are ignored unless they hide a bug.
- Parses model output defensively: markdown fences, smart quotes and trailing commas are stripped before the JSON is read.

## Screenshots / demo

![Terminal capture of python3 ./proctor --help (2026-11-09).](docs/screenshot-cli.png)

![reproducible with docs/demo-factcheck.py — the real review.check() code path. The model-style reply is a fixture; what check() keeps and drops is the real logic (2026-11-09).](docs/screenshot-factcheck.png)

## Quick start

Prerequisites: Python 3.10 or newer (CI runs 3.10 and 3.12), `pip`, and `requests`.

```bash
git clone https://github.com/casareanderson/proctor.git
cd proctor
pip install requests
python3 ./proctor --help
```

Success looks like the usage text in the first screenshot above. Opt-in the message model: see Configuration and [docs/SETUP.md](docs/SETUP.md).

## Usage

```bash
# review the working-tree changes
git diff | python3 ./proctor diff -

# review a saved patch
python3 ./proctor diff path/to.patch

# review a GitHub PR (GITHUB_TOKEN lifts the unauthenticated rate limit)
GITHUB_TOKEN=ghp_... python3 ./proctor pr casareanderson/sieve#23

# fail (exit 1) if any fact-checked finding is high severity — for CI
git diff origin/main...HEAD | python3 ./proctor diff - --fail-on high

# every PR on a repo, on a timer
for n in $(gh pr list --json number --jq '.[].number'); do
  gh pr diff "$n" > "/tmp/pr-$n.patch"
  GITHUB_TOKEN=$GH_TOKEN ./proctor pr "owner/repo#$n"
done
```

Example output (the `render` format): the patch adds a shell call built from an untrusted filename.

```
proctor — changes
The patch adds a shell call built from an untrusted filename.

  🔴 [app/upload.py:41] shell injection — subprocess.run(f"...{filename}...", shell=True) with an untrusted filename
  🟡 [app/upload.py] missing size cap — the file is read into memory with no limit
```

Exit codes: `0` after a successful review, whatever the verdict; `1` when the diff cannot be read or fetched, the model is unreachable or refused (e.g. a plain-http endpoint), or — only with `--fail-on LEVEL` — when at least one finding that survived the fact-check is at or above `LEVEL` (`medium` matches the model's `med`; an unknown severity counts as `low`); `2` for a usage error. See [`examples/proctor-review.yml`](examples/proctor-review.yml) for a GitHub Actions workflow you can copy into another repo, and [docs/EXAMPLES.md](docs/EXAMPLES.md) for more recipes.

## Configuration

| Variable | Default | What it does |
|---|---|---|
| `MENTOR_URL` (or `OPENROUTER_URL`) | `https://openrouter.ai/api/v1` | endpoint base for `/chat/completions`; must be `https://` unless the host is `localhost`, `127.0.0.1` or `::1` |
| `MENTOR_ALLOW_INSECURE_HTTP` | unset | set to `1` to accept a plain-http endpoint on another host (e.g. a LAN Ollama) — the diff and key then travel unencrypted |
| `MENTOR_MODEL` | `qwen/qwen3.7-flash` | the model name |
| `MENTOR_API_KEY` (or `OPENROUTER_API_KEY`) | — | the API key |
| `GITHUB_TOKEN` | — | GitHub API auth, only for `proctor pr` |

All read in [`review.py`](review.py) / the CLI; `docs/SETUP.md` has the full endpoint and model notes. Set the key and model, then run a command from Usage.

## How it works

`proctor` sends one request per review. The model gets a fixed system prompt that defines the scope and the JSON schema, plus the diff (with the PR title when reviewing a PR), after secret redaction and the 24,000-byte cut. The reply is parsed and then run through `check()`, which rebuilds a map of every file and hunk in the diff from the `diff --git` / `+++ b/` / `@@` lines and verifies each finding against it. Only findings that survive are printed.

```mermaid
flowchart LR
    A[git diff] --> B[proctor diff -]
    B --> C[review.review]
    D[PR title / body] -. proctor pr .-> C
    C --> E[POST /chat/completions - one call,<br/>temperature 0.1, max_tokens 2000]
    E --> F[parse JSON - strip fences,<br/>smart quotes, trailing commas]
    F --> G[check - verify file and line<br/>against the diff map]
    G --> H{file in diff?}
    H -- no --> I[dropped]
    H -- yes --> J{line inside hunks?}
    J -- no --> K[line cleared, line_unverified]
    J -- yes --> L[printed finding]
    I --> M[render verdict + findings]
    K --> M
    L --> M
```

Project structure:

```
proctor/
├── proctor            # CLI: diff / pr commands, console rendering
├── review.py          # system prompt, redaction, model call, JSON parsing, fact-check (check)
├── tests/             # pytest; the HTTP layer is faked, no model is called
├── examples/
│   └── proctor-review.yml  # PR-review workflow to copy into other repos (not active here)
├── .github/workflows/ci.yml  # pytest on Python 3.10 and 3.12
├── CHANGELOG.md
├── docs/
│   ├── EXAMPLES.md    # worked examples, GitHub Actions recipe
│   ├── SETUP.md       # endpoint, model, GitHub token setup
│   ├── screenshot-cli.png        # help output (2026-11-09)
│   ├── screenshot-factcheck.png  # fact-check demo (2026-11-09)
│   └── demo-factcheck.py         # reproduces the fact-check screenshot
└── LICENSE            # AGPL-3.0
```

## Status, limits and real results

- Runs on Python 3.10 and newer. The f-string escapes that broke Python 3.11 and older (PEP 701 is 3.12+) were removed; CI runs the tests on 3.10 and 3.12.
- End-to-end review against a live model has **not been measured** (no API key in the test environment, 2026-11-09). The CLI, parsing and fact-check paths were verified without a model (see Screenshots).
- It sees only the diff: code around the change, the ticket and intent are invisible. The diff is cut at 24,000 bytes (`MAX_DIFF`, on a line boundary). A cut review is never silent: the result carries `truncated: true`, `reviewed_bytes` and `diff_bytes`, the output starts with a `WARNING: diff truncated` line, the summary starts with "Partial review", and an `approve` verdict is lowered to `comment` (a `changes` or `comment` verdict is kept) — nothing can be said about the part that was not read. Split large changes to get a full review.
- Redaction is pattern-based and best-effort: it catches common token formats, not every secret. Do not rely on it as your only control for sending code to a third-party model.
- The fact-check catches wrong files and lines, not a wrong judgement on a real line. Read the `why`, don't rubber-stamp it.
- It is advisory: the CLI only prints. `--fail-on` lets a CI job fail on a finding; it never approves or merges anything.

## Licence and credits

AGPL-3.0-or-later (see [LICENSE](LICENSE)). `proctor` was extracted from [warden](https://github.com/casareanderson/warden)'s PR reviewer; sibling tools in the same family: warden (server + console), sieve (vulnerability scanner), ephor (AI-agent exposure) and farrier (patch applier).
