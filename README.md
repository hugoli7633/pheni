# フェニ酱

Privacy-first intake assistant for a workers' majority representative.
Members describe an issue anonymously; フェニ酱 helps turn it into an
anonymised summary that the member confirms before anything is kept.

- Requirements: [PROJECT_SPEC.md](PROJECT_SPEC.md)
- Rules for contributors and agents: [CLAUDE.md](CLAUDE.md)
- Status: **P0** (skeleton, privacy test harness, local LLM client)

## Privacy constraints (enforced by `tests/privacy/`)

1. No identity: no login, no name/email. IPs exist only as an in-memory HMAC with a daily-rotating random salt.
2. Raw conversation lives only in process memory and is wiped on end, idle timeout, max age and shutdown.
3. Logs contain only event type, duration and error code. Access logs are off.
4. Only member-confirmed, anonymised summaries are kept, age-encrypted with a public key (P1).
5. The chat service calls no external AI; its only egress is the configured local OpenAI-compatible endpoint.
6. Every page shows the deployed commit hash.

## Layout

```
app/
  config.py        settings from env vars
  logs.py          privacy log filter (event / duration_ms / error_code only)
  version.py       deployed commit hash
  guard/           guard harness; P0: daily-salted IP hashing
  task/            state machine (P1); P0: in-memory session store
  llm/             OpenAI-compatible client, egress allowlist, input wrapping
  storage/         age encryption, upload queue, ticket index (P1)
  web/             FastAPI app: GET / and GET /healthz
prompts/           public per-state prompts (P1)
config/            limits / categories / announcements tables
cli/               representative's offline tools (P3)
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

`.github/workflows/ci.yml` runs three jobs on every PR: `lint` (ruff),
`unit` and `privacy`. Mark `privacy` (and the others) as required status
checks in the branch protection rule for `main`. `.github/CODEOWNERS`
routes changes to `tests/privacy/` to the representative.
