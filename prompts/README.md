# prompts/

One public system prompt per LLM-using state of the task state machine
(`app/task/machine.py`):

| file | state | output schema (`app/task/schemas.py`) |
|---|---|---|
| `clarify.md` | CLARIFY | `ClarifyOutput` |
| `categorize.md` | CATEGORIZE | `categorize_schema()` (ids from `config/categories.yaml`) |
| `anonymize.md` | ANONYMIZE (opinions and FEEDBACK) | `AnonymizeOutput` |

The representative's CLI has its own prompts, also public: `summarize.md`
(`pheni summarize`, local LLM) and `draft/{ja,zh}.md` (`pheni draft`, sent to
the Anthropic API from the representative's computer only, never from the chat
service; `{{kind}}` is filled by code with the agenda / letter label).

`anonymize.md` may also return `maternity_summary` (pregnancy / maternity
context kept in generic words) next to the generalised `summary`. Code
(`app/task/maternity.py`) decides whether the member is offered that choice
on the confirm screen; only the chosen text is saved.

INTAKE, CONFIRM, SUBMIT, STATUS and FEEDBACK entry do not call the LLM.
The LLM fills only the schema and never chooses the next state.

Member text is passed as a JSON data envelope in the user message
(`app.llm.messages.wrap_user_input`), never concatenated into these prompts.
The only template variable is `{{categories}}`, filled by code from config.

## Language

The conversation is bilingual; the member picks Japanese or Simplified
Chinese per session, and the anonymised summary is written in that language.

- Japanese: the files in this directory.
- Chinese: `zh/<state>.md`, equivalent to the Japanese ones. **Change both
  languages together.**

There is no fallback from one language to the other: a missing file fails
startup. Each (language, state) prompt is read once and cached. A leading
`<!-- ... -->` comment is a note for readers and is stripped before the
prompt is sent.
