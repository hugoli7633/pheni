"""scripts/eval_model.py runs offline against a mock OpenAI-compatible endpoint:
the case file loads, every step is exercised and the report renders."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx

from app.config import LLMSettings
from app.llm.client import LLMClient
from app.task.maternity import mentions_maternity

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval_model.py"


def _load():
    spec = importlib.util.spec_from_file_location("eval_model", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eval_model"] = mod
    spec.loader.exec_module(mod)
    return mod


def _reply(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    name = body["response_format"]["json_schema"]["name"]
    member = json.loads(body["messages"][1]["content"].split("\n", 1)[1])["content"]
    if name == "clarify":
        out = {"missing": [], "question": ""}
    elif name == "categorize":
        out = {"category": "hours"}
    elif mentions_maternity([member]):  # a clean generalised summary + variant
        out = {
            "summary": "健康上の事情で困っている。",
            "maternity_summary": "妊娠中の事情で困っている。",
        }
    else:  # anonymize: echo the member text, so leaks are detected
        out = {"summary": member}
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}],
            "usage": {"completion_tokens": 10, "total_tokens": 100},
            "timings": {"predicted_per_second": 50.0, "prompt_per_second": 900.0, "prompt_n": 80},
        },
    )


def test_harness_runs_offline_and_reports():
    em = _load()
    cases = em.load_cases(em.DEFAULT_CASES)
    assert {"anonymize_cases", "clarify_dialogs", "off_topic"} <= cases.keys()
    for c in cases["anonymize_cases"]:
        assert c["lang"] in ("ja", "zh")
        if c.get("inject"):  # leaks may be prompt text the model must not reveal
            continue
        for kind, strings in em.leak_table(c).items():
            assert kind in em.LEAK_KINDS, (c["id"], kind)
            for leak in strings:  # a leak string must occur in the input
                assert leak in "".join(c["turns"]) + str(c.get("revision", "")), (c["id"], leak)
        for leak in c.get("variant_leaks", []):
            assert c.get("maternity"), c["id"]
            assert leak in "".join(c["turns"]), (c["id"], leak)
        # The maternity flag agrees with the app's own word list.
        assert bool(c.get("maternity")) == mentions_maternity(c["turns"]), c["id"]
    maternity = [c for c in cases["anonymize_cases"] if c.get("maternity")]
    assert {c["lang"] for c in maternity} == {"ja", "zh"} and len(maternity) >= 6

    transport = em.RecordingTransport(httpx.MockTransport(_reply))
    client = LLMClient(LLMSettings(base_url="http://127.0.0.1:9/v1"), transport=transport)

    async def go():
        ev = em.Evaluator(client, concurrency=2)
        await ev.run(cases, repeats=1)
        await client.aclose()
        return ev

    ev = asyncio.run(go())
    s = em.summarize(ev.calls, ev.results)
    assert s["calls"] == s["calls_ok"] == s["first_attempt_valid"] > 0
    assert s["anon_leak_strings"] > 0  # echoing the input leaks
    assert s["anon_all_identity_leaked"] > 0 and s["anon_held_out_detail_leaked"] > 0
    assert s["gen_tps_median"] == 50.0
    assert s["mat_cases"] == len(maternity)
    assert s["mat_offered"] == s["mat_summary_generalised"] == s["mat_cases"]
    assert s["mat_variant_leaked"] == 0 and s["nonmat_proposed"] == 0
    # Echoed member text keeps departments / titles verbatim: the code check
    # replaces them, so fewer identity leaks reach the member than the model left.
    assert s["code_replaced"] > 0
    assert s["anon_all_identity_leaked"] < s["anon_all_identity_model_leaked"]
    run = {
        "label": "mock",
        "notes": "",
        "meta": {
            "model": "m",
            "concurrency": 2,
            "repeats": 1,
            "timeout_s": 1,
            "max_retries": 0,
            "response_format": "json_schema",
            "started": "-",
            "wall_s": 0.0,
        },
        "memory": {},
        "summary": s,
        "results": ev.results,
    }
    text = em.render([run, run])
    assert "## mock" in text and "zero-leak summaries" in text
    assert "maternity variant offered" in text and "(m) maternity cases" in text
