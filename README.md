# フェニ酱

中文说明：[README.zh.md](README.zh.md)

Privacy-first intake assistant for a workers' majority representative.
Members describe an issue anonymously; フェニ酱 helps turn it into an
anonymised summary that the member confirms before anything is kept.

- Requirements: [PROJECT_SPEC.md](PROJECT_SPEC.md)
- Rules for contributors and agents: [CLAUDE.md](CLAUDE.md)
- Status: **P0–P4 implemented** (state machine, web UI with guard, age-encrypted storage, tickets, representative CLI, feedback → public GitHub issues)

## Privacy constraints (enforced by `tests/privacy/`)

1. No identity: no login, no name/email. IPs exist only as an in-memory HMAC with a daily-rotating random salt.
2. Raw conversation lives only in process memory and is wiped on end, idle timeout, max age and shutdown.
3. Logs contain only event type, duration and error code. Access logs are off.
4. Only member-confirmed, anonymised summaries are kept, age-encrypted with a public key (P1). Exception (owner decision 2026-12-16, [PROJECT_SPEC §1](PROJECT_SPEC.md)): feedback about the system (kind=feedback) is anonymised by the local LLM and, after the member is told it will be public and confirms, is published unencrypted as a public GitHub issue (label `member-feedback`) containing only the confirmed anonymised text and its language.
5. The chat service calls no external AI; its only egress is the configured local OpenAI-compatible endpoint. Exception ([PROJECT_SPEC §1](PROJECT_SPEC.md)): system feedback published as public GitHub issues is public and may be read by maintainers and coding AIs; the chat service still calls no external AI, and its only other egress is the GitHub API, used solely to publish these issues.
6. Every page shows the deployed commit hash.

## Layout

```
app/
  config.py        settings from env vars
  logs.py          privacy log filter (event / duration_ms / error_code only)
  version.py       deployed commit hash
  guard/           guard harness: access code, rate limits, circuit breaker, off-topic checks
  task/            state machine; in-memory session store
  llm/             OpenAI-compatible client, egress allowlist, input wrapping
  storage/         age encryption, outbox, ticket index, submit hook, feedback-issue queue, GitHub issues client
  web/             FastAPI + Jinja2 + HTMX pages; locales/ (UI text), static/ (vendored htmx)
scripts/           dev_run.sh, throwaway dev key + decrypt helpers
prompts/           public per-state prompts
config/            limits / categories / announcements tables
cli/               representative's offline tools
deploy/            caddy (no access log), macos, linux
tests/privacy/     privacy constraint tests (protected, see CLAUDE.md)
tests/unit/        everything else
docs/              handover and member-facing docs
```

## Run

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/) (pip works too, see below).

```sh
uv sync
cp .env.example .env            # then edit; or export the variables
set -a; . ./.env; set +a
uv run python -m app            # http://127.0.0.1:8000  (GET /healthz)
```

The LLM endpoint must be a local or private host (`127.0.0.1`, LAN, Docker
service name, tailnet). Hosted AI APIs are refused. A self-operated model
server on a public host needs `PHENI_LLM_ALLOW_REMOTE=1`.

Without uv:

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e . pytest ruff
python -m app
```

## Full local flow (development)

Everything below stays on your machine. The age key here is a **throwaway
test key**; the representative's real key pair is generated offline and only
its public half is ever configured on a server.

1. Start a local OpenAI-compatible model server, e.g. Ollama
   (`ollama serve`, `ollama pull qwen2.5:7b-instruct`), and point the app at
   it in `.env` (`PHENI_LLM_BASE_URL`, `PHENI_LLM_MODEL`). If your server does
   not support `response_format: json_schema`, set
   `PHENI_LLM_RESPONSE_FORMAT=json_object`.
2. Generate a throwaway key pair. The private key goes to
   `data/dev-keys/age-identity.key` (git-ignored, mode 0600, outside the
   app's data dir); the public key is exported for this shell:

   ```sh
   eval "$(uv run python scripts/dev_keygen.py)"
   # or, with the age CLI:  age-keygen -o data/dev-keys/age-identity.key
   #   export PHENI_AGE_RECIPIENTS=$(age-keygen -y data/dev-keys/age-identity.key)
   ```
3. Run the app (plain HTTP on 127.0.0.1, so the cookie's Secure flag is off;
   data goes to `data/dev/`):

   ```sh
   scripts/dev_run.sh                  # http://127.0.0.1:8000/
   ```
   Without a key at all: `PHENI_DEV_FAKE_STORAGE=1 scripts/dev_run.sh` keeps
   submissions in memory and shows a yellow DEV banner.
4. In the browser: 「意見を伝える」 → describe something → answer the
   follow-up → check the anonymised summary (try 「修正する」 with a note) →
   「この内容で送信する」 → note the ticket number. Then 「進捗を確認する」 with
   that number shows 受付済み. Stop the model server mid-flow to see the
   degraded static form.
5. Check what was stored. Only `data/dev/outbox/*.age` (ciphertext) and
   `data/dev/tickets.sqlite3` (ticket hash → status, date) exist. Decrypt
   with the **test** identity:

   ```sh
   uv run python scripts/dev_decrypt.py
   # or: age -d -i data/dev-keys/age-identity.key data/dev/outbox/<file>.age
   ```
   You get `{"schema", "ticket", "kind", "category", "summary", "degraded",
   "date"}` and nothing the member typed verbatim.
6. Clean up: `rm -rf data/dev data/dev-keys`.

Production runs `python -m app` behind Caddy over HTTPS with
`PHENI_COOKIE_SECURE=1` (the default) and the representative's real public
key; it refuses to start without a valid `PHENI_AGE_RECIPIENTS`, and in
production mode also refuses to start without a configured access code
(`PHENI_DATA_DIR/access_code.json`, see `docs/handover.md` §4.8).

### Web layer notes

- Pages are server-rendered (Jinja2) and work without JavaScript; htmx 2.0.4
  (vendored, SRI pinned, see `app/web/static/VENDOR.md`) swaps only `<main>`.
  htmx's history cache is off so no page snapshot lands in `localStorage`.
- Session id lives in an `HttpOnly; SameSite=Strict; Secure` cookie, set only
  once the member picks an option. Every POST is checked for same-origin
  (`Sec-Fetch-Site` / `Origin`) and carries an HMAC CSRF token. Responses are
  `Cache-Control: no-store` with a strict CSP (`'self'` only).
- Bilingual (Japanese / Simplified Chinese): the member picks the language
  on the start page (default from `Accept-Language`, else `PHENI_LANG`). The
  choice lives in the in-memory session; before a session exists, pressing
  the switch sets a `pheni_lang` cookie holding only `ja` or `zh`. UI text is
  in `app/web/locales/{ja,zh}.yaml` (same keys, checked by a test), prompts in
  `prompts/` (ja) and `prompts/zh/`. The saved summary is in the member's
  language and the submission JSON records it as `lang`.
- Guard (access code, rate limits, circuit breaker) plugs in at
  `app/web/guard_hook.py`: `python -m app` runs the real chain
  (`app.guard.GuardChain`); `AllowAll` is only for tests.

## Representative CLI

The representative's offline tools (PROJECT_SPEC §7) install as `pheni`.
Today it has the `decrypt`, `summarize`, `draft`, `ticket`, `publish` and `feedback` commands.

### `pheni decrypt` — the only place the private key lives

Runs **only on the representative's own computer** (PROJECT_SPEC §1.4). The
private key is passed with `--identity` (a required flag; it is never read
from an environment variable) and never leaves the machine. Sync the `.age`
files from your Google Drive with rclone yourself — this command does not
call rclone.

```sh
# 1. Sync the encrypted summaries (your own rclone setup):
#    rclone sync gdrive:pheni-outbox ~/pheni-work/inbox   (outside the repo)
# 2. The identity file must be private (owner-only), or the command refuses:
chmod 600 ~/.config/pheni/age-identity.key
# 3. Decrypt into a fresh private temp directory (printed at the end):
pheni decrypt --in ~/pheni-work/inbox --identity ~/.config/pheni/age-identity.key
#    ... or choose the folder yourself (it must not exist or be empty):
pheni decrypt --in ~/pheni-work/inbox --identity ~/.config/pheni/age-identity.key \
  --out ~/pheni-work/decrypted   # must be outside any git working tree
```

Output: `submissions.jsonl` (one confirmed summary per line, sorted by date
then ticket) plus `summary.txt` (counts per kind / category / lang /
degraded) and `sources.json` (record id → the `.age` file names it came
from, so `pheni feedback done` can name the Drive file to delete; local use
only, never share it). All are written mode 0600 into a mode 0700 folder,
and `--out` inside a git working tree is refused. A file that
fails to decrypt or fails schema validation (versions 1 and 2) is reported
by file name only, counted, and skipped. When done, **delete the output
folder** — it holds plaintext summaries.

Exit codes: 0 all files ok, 1 at least one file failed, 2 usage error (e.g.
identity file is group-/world-readable, or `--out` is not empty).

### `pheni summarize` — cluster summaries into themes with the local LLM

Reads the `submissions.jsonl` that `pheni decrypt` produced and asks the
**local** LLM (the same `PHENI_LLM_BASE_URL` / `PHENI_LLM_MODEL` /
`PHENI_LLM_API_KEY` settings and egress allowlist as the chat service — never
a hosted AI) to merge near-duplicate opinions into themes, per category.
Batches of at most 20 summaries per call; returned ticket ids are validated
against the input and counts are recomputed from them. If the LLM is
unavailable or answers with invalid JSON, the report degrades gracefully: the
category is listed without themes and marked
`(LLM unavailable: themes not generated)`. Degraded (member-written, not
LLM-anonymised) submissions are marked in the report so you review them
first.

```sh
pheni summarize --in ~/pheni-work/decrypted      # -> <in>/summary_report.md
pheni summarize --in ~/pheni-work/decrypted --kind feedback --lang zh --out ~/pheni-work/report.md
```

`--out` defaults to `<in>/summary_report.md` and is created mode 0600 with
`O_EXCL` (an existing file is never overwritten). stdout carries only the
output path and totals — never summary text. Exit codes: 0 ok (including the
LLM-unavailable fallback), 2 usage/data error (missing input, `--out`
exists, no valid submissions).

### `pheni draft` — draft agenda items / an opinion letter with Claude

The **only** place the project calls a hosted AI (PROJECT_SPEC §1.5, §7):
it runs on the representative's own computer and sends the anonymised summary
report to the Anthropic Messages API (pay as you go) with plain `httpx`. No AI
SDK is installed, and nothing in `app/` imports it, so the chat service still
cannot reach a hosted AI (`tests/unit/test_cli_draft.py`,
`tests/privacy/test_c5_no_external_ai.py`).

A raw `summary_report.md` always lists ticket ids, so make a share copy
first, read it, then draft from that copy:

```sh
pheni draft --prepare --in ~/pheni-work/decrypted/summary_report.md
#   -> summary_report.share.md (no network): ticket ids, the degraded list,
#      unassigned and LLM-fallback listings removed. Read it and edit by hand.
pheni draft --in ~/pheni-work/decrypted/summary_report.share.md --dry-run   # print the request body, send nothing
pheni draft --in ~/pheni-work/decrypted/summary_report.share.md --kind letter --lang zh
#   shows the exact request body, asks y/N (skip with --yes), writes draft_letter_zh.md
```

- **What is sent:** the model id, `max_tokens`, the public system prompt
  `prompts/draft/<lang>.md`, and one user message holding the report between
  `<summary_report>` … `</summary_report>` as data. Nothing else.
- **Refused before any network call (exit 2):** anything that normalises to a
  ticket id, an e-mail address, a phone number, the summarize fallback marker,
  the `<summary_report>` delimiters, or a report over 64 KiB. The error lists
  kinds and line numbers only, never the matched text.
- **Key:** only from the `ANTHROPIC_API_KEY` environment variable (there is no
  flag for it). It is never printed, logged or written; error messages carry
  neither the key nor the request body. Keep it in the macOS keychain and
  pass it to one command at a time:
  ```sh
  security add-generic-password -a "$USER" -s pheni-anthropic -w   # prompts for the key once
  ANTHROPIC_API_KEY="$(security find-generic-password -a "$USER" -s pheni-anthropic -w)" \
    pheni draft --in ~/pheni-work/decrypted/summary_report.share.md
  ```
- **Model:** `PHENI_DRAFT_MODEL`, default `claude-opus-5-5`.
- **Output:** `--out`, default `draft_<kind>_<lang>.md` next to `--in`, mode
  0600, `O_EXCL` (never overwritten), refused inside a git working tree. It is
  a draft for the representative to edit; the prompt forbids facts or numbers
  that are not in the report.

`--kind agenda` (default) drafts agenda items for labour-management talks;
`--kind letter` drafts an opinion letter to the company. Exit codes: 0 ok
(also `--dry-run` and answering N), 1 API failure (one message each for
401/403, 429, 5xx, timeout / network, refusal), 2 usage or data error.

### `pheni feedback` — encrypted member feedback → local agent brief

This command now handles only **encrypted** system feedback (kind=feedback):
degraded feedback (the static form used when the LLM is unavailable, not
LLM-anonymised) and feedback stored before 2026-12-16. It turns those records
from a `pheni decrypt` folder into a local task brief for a coding agent
(PROJECT_SPEC §8). Confirmed, LLM-anonymised feedback is published as public
GitHub issues labelled [`member-feedback`](https://github.com/hugoli7633/pheni/issues?q=label%3Amember-feedback)
instead, so `pheni feedback` never sees them. Full walkthrough (in
Chinese): [docs/feedback-flow.md](docs/feedback-flow.md).

```sh
pheni feedback list ~/pheni-work/decrypted                  # id, date, first line (opinions skipped)
pheni feedback brief ~/pheni-work/decrypted <id> [--out FILE]
pheni feedback done ~/pheni-work/decrypted <id> [--yes]     # delete after handling (§6)
```

The brief (mode 0600, `O_EXCL`, refused inside a git working tree) holds the
feedback text, the rules the agent must follow and a PR template. For these
encrypted records, **the feedback text must never go into the public repo**
— issues, PR bodies and commits refer to it only as "member feedback".
`done` removes the record from
`submissions.jsonl` and the default brief, and prints the `.age` file name to
delete from Google Drive (from `sources.json`). Exit codes: 0 ok, 1 `done` cancelled, 2 usage/data error.

### `pheni ticket` — statuses against the ticket index

Works directly on the chat service's `tickets.sqlite3` (ticket hash →
status only); conversation content never reaches it and ticket hashes are
never printed.

```sh
# DB location: --data-dir, else $PHENI_DATA_DIR, else ./data (tickets.sqlite3).
# A missing database is an error (exit 2), never created empty.
pheni ticket set ABCD-EFGH-JKMN closed     # ids normalise: case/dashes/full width OK
pheni ticket set ABCD-EFGH-JKMN 会社に提出済み   # ja/zh status labels are aliases
pheni ticket get abcd-efgh-jkmn            # prints code + ja/zh labels
pheni ticket stats                         # counts per status only
```

Statuses: `received`, `discussing`, `submitted_to_company`, `answered`,
`closed`. Exit codes: 0 ok, 2 usage/data error.

### `pheni publish` — the monthly public progress report

Generates the Markdown report the representative posts for **all** members
(PROJECT_SPEC §7). Everything in it is public, so it never contains ticket
ids, ticket hashes, summaries or dates finer than the month; counts of 1–2
are shown as `3件未満 / 少于3件` (0 shows as 0) so a small number can never
single out one member. The ticket index is opened read-only (`mode=ro`), so
publishing can never modify the database. No LLM call is made.

```sh
pheni publish --month 2026-05                       # -> ./publish-2026-05.md
pheni publish --month 2026-05 --topics ./topics.yaml --commit abc1234
```

A complete `topics.yaml` example — both shapes are accepted: a mapping with a
top-level `topics:` key, or a bare top-level list. `status` may be a status
code or a ja/zh label; it is always rendered as the localised label, never as
the code:

```yaml
topics:
  - title_ja: 画面の読み上げ
    title_zh: 屏幕朗读
    status: submitted_to_company  # -> 会社に提出済み / 已提交公司
    note_ja: 来週までに返答予定
    note_zh: 下周前答复
```

```yaml
# A bare top-level list works the same way:
- title_ja: 画面の読み上げ
  title_zh: 屏幕朗读
  status: 会社に提出済み
```

The report is one Markdown file — a Japanese section built from
`config/publish_template_ja.md`, then a Chinese section from
`config/publish_template_zh.md` — with the month, per-status counts (labels
from the web locales), the topics you hand-wrote in `--topics` (a small YAML:
`{title_ja, title_zh, status, note_ja, note_zh}`; a malformed file is exit 2
naming the offending field, never a crash), the deployed commit hash (only
with `--commit`, omitted otherwise) and a fixed footer on how data is handled.
The index stores `updated_at` as a date only, so when the creation month of a
ticket is not knowable the report says so and shows current totals only. Because
the counts are cumulative up to the run date, the “current situation” heading
names the month the report was actually generated in, not `--month`.

`--out` defaults to `publish-YYYY-MM.md` and is written mode 0600 with
`O_EXCL` (never overwritten). Exit codes: 0 ok, 2 usage/data error (bad
`--month`/`--commit`, missing or malformed `--topics`, `--out` exists).

## Test

```sh
uv run ruff check . && uv run ruff format --check .
uv run pytest tests/unit         # unit tests (LLM client uses an in-process fake server)
uv run pytest tests/privacy      # privacy constraints
PHENI_PRIVACY_STRICT=1 uv run pytest tests/privacy   # release gate: pending checks fail
```

No test touches the network.

### Pending privacy checks

Checks that need later-phase code (age encryption, ticket index, state
machine, rate limiter...) live in `tests/privacy/test_pending.py` as
`@pytest.mark.pending(phase=..., constraint=..., reason=...)`. They are listed
in a **PENDING privacy constraints** section at the end of every run. Any
other skip or xfail under `tests/privacy/` fails the run, so a check cannot be
switched off quietly.

## CI

`.github/workflows/ci.yml` runs five jobs on every pull request: `lint`
(ruff), `unit`, `privacy`, `privacy-scope` and `e2e` (headless Chromium).
Mark `privacy` (and the others) as required status
checks in the branch protection rule for `main`. `.github/CODEOWNERS`
routes changes to `tests/privacy/` to the representative.
