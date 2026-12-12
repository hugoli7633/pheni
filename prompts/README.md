# prompts/

One public system prompt per LLM-using state of the task state machine
(`app/task/machine.py`):

| file | state | output schema (`app/task/schemas.py`) |
|---|---|---|
| `clarify.md` | CLARIFY | `ClarifyOutput` |
| `categorize.md` | CATEGORIZE | `categorize_schema()` (ids from `config/categories.yaml`) |
| `anonymize.md` | ANONYMIZE (opinions and FEEDBACK) | `AnonymizeOutput` |

INTAKE, CONFIRM, SUBMIT, STATUS and FEEDBACK entry do not call the LLM.
The LLM fills only the schema and never chooses the next state.

Member text is passed as a JSON data envelope in the user message
(`app.llm.messages.wrap_user_input`), never concatenated into these prompts.
The only template variable is `{{categories}}`, filled by code from config.

## Language

The files here are Japanese (the default, `PHENI_LANG=ja`). For another
language put translations in `prompts/<lang>/<state>.md` (e.g.
`prompts/zh/clarify.md`) and set `PHENI_LANG`; missing files fall back to the
ones in this directory. A leading `<!-- ... -->` comment is a note for readers
and is stripped before the prompt is sent.
