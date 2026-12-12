## Summary

<!-- What changed and why, in your own words. If this comes from member feedback,
write "member feedback" — never quote or paraphrase the member's text. -->

## Privacy checklist (PROJECT_SPEC §1)

- [ ] No raw member text anywhere in this PR (code, tests, fixtures, commits, this description)
- [ ] No identity data (names, emails, IPs, ticket numbers)
- [ ] No new external calls from the chat service; LLM only via the configured local endpoint
- [ ] Logs carry only event type, duration, error code
- [ ] `tests/privacy/` untouched — or this is a separate PR that changes only `tests/privacy/`, with reasons below

## Test plan

- [ ] `uv run ruff check .` / `uv run ruff format --check .`
- [ ] `uv run pytest`
