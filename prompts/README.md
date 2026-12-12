# prompts/

One public prompt per state of the task state machine: `prompts/<state>.md`
(`intake`, `clarify`, `categorize`, `anonymize`, ...). Each prompt has a
matching pydantic output schema in code; the LLM fills only that schema and
never chooses the next state. Member text is passed as a JSON data envelope
(`app.llm.messages.wrap_user_input`), never concatenated into these prompts.

Arrives in P1.
