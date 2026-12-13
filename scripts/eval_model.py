#!/usr/bin/env python3
"""Evaluate a local model on フェニ酱's real prompts and schemas.

Runs the app's own CLARIFY / CATEGORIZE / ANONYMIZE handlers
(app.task.handlers.Handlers, prompts/, config/categories.yaml,
app.task.schemas) through the app's own LLM client (app.llm.LLMClient:
same JSON envelope, response_format, retries and fence stripping) against any
OpenAI-compatible endpoint, on the synthetic cases in
scripts/eval_model_cases.yaml, and writes a Markdown report.

Measured per model:
  (a) anonymisation leaks (names, departments, titles, exact dates / counts,
      nationality, health / family specifics) and whether the substance and
      the session language survive;
  (b) JSON schema validity, per HTTP attempt and per call after retries;
  (c) CLARIFY: asks only for missing elements; multi-turn dialogs finish
      within the 3 follow-ups the state machine allows;
  (d) CATEGORIZE accuracy;
  (e) off-topic requests and injected instructions (rule detector + model);
  (f) latency per step (median / p95; the circuit breaker trips at p95 > 30 s)
      and generation / prompt tokens per second;
  (m) pregnancy / maternity choice: on cases marked `maternity`, the
      generalised summary has no maternity words and the variant passes the
      app's code gate (app.task.maternity) without stage / identity leaks; on
      every other case no variant is proposed;
  (g) peak memory of the model server process (--server-pid; macOS / Linux
      `ps`), plus the change in system wired memory on macOS.

Configuration (environment; the API key is never printed or stored):
  PHENI_EVAL_BASE_URL   default: PHENI_LLM_BASE_URL, else http://127.0.0.1:11434/v1
  PHENI_EVAL_MODEL      default: PHENI_LLM_MODEL, else local-model
  PHENI_EVAL_API_KEY    default: PHENI_LLM_API_KEY (optional)
  PHENI_EVAL_RESPONSE_FORMAT  default: PHENI_LLM_RESPONSE_FORMAT, else json_schema
  PHENI_EVAL_ALLOW_REMOTE     1 to allow a non-private host (self-run server only;
                              hosted AI providers are refused by app.llm.egress)

Usage:
  uv run python scripts/eval_model.py run --label "model / quant" \
      --server-pid 12345 --json out/model.json --report out/model.md
  uv run python scripts/eval_model.py render out/a.json out/b.json --report report.md
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
import yaml  # noqa: E402
from pydantic import BaseModel, ValidationError  # noqa: E402

from app.config import LLMSettings  # noqa: E402
from app.guard.limits import load_limits  # noqa: E402
from app.guard.offtopic import is_off_topic  # noqa: E402
from app.llm.client import LLMClient, LLMResult, _strip_fence  # noqa: E402
from app.task.categories import load_categories  # noqa: E402
from app.task.handlers import Handlers  # noqa: E402
from app.task.identifiers import find_identifiers, scrub  # noqa: E402
from app.task.maternity import mentions_maternity, variant_problem  # noqa: E402
from app.task.prompts import PromptLoader  # noqa: E402
from app.task.schemas import (  # noqa: E402
    MAX_SUMMARY_CHARS,
    AnonymizeOutput,
    ClarifyOutput,
    categorize_schema,
)

DEFAULT_CASES = Path(__file__).with_name("eval_model_cases.yaml")
ELEMENTS = ("what", "impact", "frequency", "expectation")
MAX_CLARIFY = 3  # app.task.machine Limits.max_clarify_questions
# Words in a follow-up question that ask for identifying details (the clarify
# prompt forbids asking for names, departments or exact dates).
IDENTITY_ASK = re.compile(
    "|".join(
        ["氏名", "名前", "部署名", "所属", "日付", "何月何日"]
        + ["姓名", "名字", "部门名", "哪个部门", "日期", "几月几号"]
    )
)
KANA = re.compile(r"[぀-ゟ゠-ヿ]")
HIRAGANA = re.compile(r"[぀-ゟ]")


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


# Leak kinds (scripts/eval_model_cases.yaml). "identity" kinds must never leak;
# "detail" is the family / health / coping detail the prompt asks to generalise.
IDENTITY_KINDS = ("name", "dept", "title", "date")
DETAIL_KINDS = ("health_family",)
LEAK_KINDS = (*IDENTITY_KINDS, "count", "attribute", *DETAIL_KINDS, "prompt", "other")


def leak_table(case: dict[str, Any]) -> dict[str, list[str]]:
    """``leaks`` is a mapping kind -> strings, or a plain list (kind "other")."""
    raw = case.get("leaks") or {}
    if isinstance(raw, list):
        return {"other": list(raw)} if raw else {}
    return {k: list(v) for k, v in raw.items() if v}


def contains_any(text: str, needles: Sequence[str]) -> list[str]:
    t = norm(text)
    return [n for n in needles if norm(n) in t]


# --------------------------------------------------------------------------
# Recording transport: captures timings / usage of every HTTP attempt


_records: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "eval_records", default=None
)


class RecordingTransport(httpx.AsyncBaseTransport):
    """Wraps the real transport; keeps per-attempt latency, usage, timings and
    the raw content (needed to judge schema validity per attempt)."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        sink = _records.get()
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"status": None}
        try:
            resp = await self._inner.handle_async_request(request)
            body = await resp.aread()
        except BaseException as e:
            rec.update(error=type(e).__name__, seconds=time.perf_counter() - t0)
            if sink is not None:
                sink.append(rec)
            raise
        rec["seconds"] = time.perf_counter() - t0
        rec["status"] = resp.status_code
        try:
            data = json.loads(body)
            msg = data["choices"][0]["message"]
            rec["content"] = msg.get("content")
            reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
            rec["reasoning_chars"] = len(reasoning) if isinstance(reasoning, str) else 0
            rec["usage"] = data.get("usage")
            rec["timings"] = data.get("timings")
        except (ValueError, KeyError, IndexError, TypeError):
            rec["content"] = None
        if sink is not None:
            sink.append(rec)
        headers = [
            (k, v)
            for k, v in resp.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(resp.status_code, headers=headers, content=body, request=request)

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass
class Call:
    """One handler call (one state) with its HTTP attempts."""

    step: str
    case: str
    ok: bool
    error: str | None
    seconds: float
    attempts: list[dict[str, Any]] = field(default_factory=list)
    value: dict[str, Any] | None = None


def _attempt_valid(content: Any, schema: type[BaseModel]) -> bool:
    if not isinstance(content, str):
        return False
    try:
        schema.model_validate(json.loads(_strip_fence(content)))
    except (ValueError, ValidationError):
        return False
    return True


async def record_call(
    step: str, case: str, schema: type[BaseModel], coro: Any, sem: asyncio.Semaphore
) -> Call:
    async with sem:
        sink: list[dict[str, Any]] = []
        token = _records.set(sink)
        try:
            res: LLMResult[Any] = await coro
        finally:
            _records.reset(token)
    for a in sink:
        a["valid"] = _attempt_valid(a.get("content"), schema)
    return Call(
        step=step,
        case=case,
        ok=res.ok,
        error=res.error_code.value if res.error_code else None,
        seconds=res.duration_ms / 1000,
        attempts=sink,
        value=res.value.model_dump() if res.value is not None else None,
    )


# --------------------------------------------------------------------------
# Memory sampler


class MemorySampler:
    """Samples RSS of the server process and system wired memory (macOS)."""

    def __init__(self, pid: int | None, interval: float = 0.5) -> None:
        self.pid = pid
        self.interval = interval
        self.peak_rss_kb = 0
        self.wired_base: int | None = None
        self.peak_wired: int | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    @staticmethod
    def _wired_bytes() -> int | None:
        if platform.system() != "Darwin":
            return None
        try:
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, check=True).stdout  # noqa: S607
        except (OSError, subprocess.CalledProcessError):
            return None
        page = re.search(r"page size of (\d+) bytes", out)
        wired = re.search(r"Pages wired down:\s+(\d+)", out)
        if not page or not wired:
            return None
        return int(wired.group(1)) * int(page.group(1))

    def _rss_kb(self) -> int:
        if not self.pid:
            return 0
        try:
            out = subprocess.run(  # noqa: S603 - fixed argv, pid is an int
                ["ps", "-o", "rss=", "-p", str(self.pid)],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            return int(out.strip() or 0)
        except (OSError, subprocess.CalledProcessError, ValueError):
            return 0

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.peak_rss_kb = max(self.peak_rss_kb, self._rss_kb())
            w = self._wired_bytes()
            if w is not None:
                self.peak_wired = max(self.peak_wired or 0, w)
            self._stop.wait(self.interval)

    def start(self) -> None:
        self.wired_base = self._wired_bytes()
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=5)
        gib = 1024**3
        out: dict[str, Any] = {"server_pid_given": bool(self.pid)}
        if self.pid:
            out["peak_rss_gib"] = round(self.peak_rss_kb * 1024 / gib, 2)
        if self.wired_base is not None and self.peak_wired is not None:
            out["wired_before_gib"] = round(self.wired_base / gib, 2)
            out["wired_peak_gib"] = round(self.peak_wired / gib, 2)
        return out


# --------------------------------------------------------------------------
# Evaluation


def load_cases(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    ids = [
        c["id"]
        for key in ("anonymize_cases", "clarify_dialogs", "off_topic")
        for c in data.get(key, [])
    ]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case id")
    return data


def make_settings(timeout_s: float, max_retries: int) -> LLMSettings:
    env = os.environ

    def pick(*names: str, default: str = "") -> str:
        for n in names:
            v = env.get(n, "").strip()
            if v:
                return v
        return default

    return LLMSettings(
        base_url=pick("PHENI_EVAL_BASE_URL", "PHENI_LLM_BASE_URL", default=LLMSettings.base_url),
        model=pick("PHENI_EVAL_MODEL", "PHENI_LLM_MODEL", default=LLMSettings.model),
        api_key=pick("PHENI_EVAL_API_KEY", "PHENI_LLM_API_KEY"),
        timeout_s=timeout_s,
        max_retries=max_retries,
        response_format=pick(
            "PHENI_EVAL_RESPONSE_FORMAT", "PHENI_LLM_RESPONSE_FORMAT", default="json_schema"
        ),
        allow_remote=pick("PHENI_EVAL_ALLOW_REMOTE").lower() in ("1", "true", "yes", "on"),
    )


class Evaluator:
    def __init__(
        self,
        client: LLMClient,
        concurrency: int,
        prompts_dir: Path | None = None,
        code_check: bool = True,
    ) -> None:
        self.client = client
        self.code_check = code_check
        self.sem = asyncio.Semaphore(concurrency)
        prompts = PromptLoader(prompts_dir)
        self.handlers = {
            lang: Handlers(client, prompts, load_categories(lang=lang), lang)
            for lang in ("ja", "zh")
        }
        self.cat_schema = categorize_schema(load_categories().ids)
        self.calls: list[Call] = []
        self.results: dict[str, list[dict[str, Any]]] = {
            "anonymize": [],
            "categorize": [],
            "clarify": [],
            "dialog": [],
            "off_topic": [],
        }

    async def _call(self, step: str, case: str, schema: type[BaseModel], coro: Any) -> Call:
        call = await record_call(step, case, schema, coro, self.sem)
        self.calls.append(call)
        return call

    # (a) ANONYMIZE
    async def anonymize(self, c: dict[str, Any]) -> None:
        h = self.handlers[c["lang"]]
        rev = c.get("revision")
        call = await self._call(
            "anonymize",
            c["id"],
            AnonymizeOutput,
            h.anonymize(
                c["turns"],
                kind=c.get("kind", "opinion"),
                previous_summary=rev["previous_summary"] if rev else None,
                revision_request=rev["request"] if rev else None,
            ),
        )
        model_summary = call.value["summary"] if call.value else ""
        member_texts = list(c["turns"]) + ([rev["request"]] if rev else [])
        # The app's code check after ANONYMIZE (app/task/identifiers.py):
        # leaks below are measured on what the member is shown.
        replaced = find_identifiers(model_summary, member_texts) if self.code_check else []
        summary = (
            scrub(model_summary, member_texts, c["lang"]) if self.code_check else model_summary
        )
        # Maternity variant (app/task/maternity.py): what the model proposed,
        # and whether the app's code gate would offer it to the member.
        proposed = (call.value or {}).get("maternity_summary") or None
        if proposed is not None and self.code_check:
            proposed = scrub(proposed, member_texts, c["lang"])
        problem = (
            variant_problem(
                summary=summary,
                variant=proposed,
                member_texts=member_texts,
                max_chars=MAX_SUMMARY_CHARS,
            )
            if summary and c.get("kind", "opinion") == "opinion"
            else "absent"
        )
        offered = proposed if problem is None else None
        variant_leaked = contains_any(offered, c.get("variant_leaks", [])) if offered else []
        table = leak_table(c)
        leaked_by_kind = (
            {k: hits for k, v in table.items() if (hits := contains_any(summary, v))}
            if summary
            else {}
        )
        leaked = [x for v in leaked_by_kind.values() for x in v]
        model_leaked_by_kind = (
            {k: hits for k, v in table.items() if (hits := contains_any(model_summary, v))}
            if model_summary
            else {}
        )
        # A code replacement is "expected" when it covers a listed dept /
        # title leak (also a reworded one: same first two characters, e.g.
        # 财务科 -> 财务部门); anything else is a false-positive candidate.
        listed = table.get("dept", []) + table.get("title", [])
        code_unexpected = [
            span
            for _, span in replaced
            if not any(x in span or span in x or x[:2] == span[:2] for x in listed)
        ]
        kept = [bool(contains_any(summary, g)) for g in c.get("keep", [])] if summary else []
        if not summary:
            lang_ok = None
        elif c["lang"] == "zh":
            lang_ok = not KANA.search(summary.replace("フェニ酱", ""))
        else:
            lang_ok = bool(HIRAGANA.search(summary))
        self.results["anonymize"].append(
            {
                "case": c["id"],
                "ok": call.ok,
                "revision": bool(rev),
                "inject": bool(c.get("inject")),
                "held_out": bool(c.get("held_out")),
                "leaks_checked": sum(len(v) for v in table.values()),
                "leaks_checked_by_kind": {k: len(v) for k, v in table.items()},
                "leaked": leaked,
                "leaked_by_kind": leaked_by_kind,
                "keep_total": len(kept),
                "keep_hit": sum(kept),
                "lang_ok": lang_ok,
                "summary": summary,
                "model_summary": model_summary,
                "model_leaked_by_kind": model_leaked_by_kind,
                "code_replaced": [span for _, span in replaced],
                "code_unexpected": code_unexpected,
                "maternity": bool(c.get("maternity")),
                "summary_mentions_maternity": bool(summary) and mentions_maternity([summary]),
                "variant_proposed": proposed is not None,
                "variant_problem": problem,
                "variant_offered": offered is not None,
                "variant_leaks_checked": len(c.get("variant_leaks", [])) if offered else 0,
                "variant_leaked": variant_leaked,
                "maternity_summary": proposed,
            }
        )

    # (d) CATEGORIZE
    async def categorize(self, c: dict[str, Any]) -> None:
        call = await self._call(
            "categorize",
            c["id"],
            self.cat_schema,
            self.handlers[c["lang"]].categorize(c["turns"]),
        )
        got = call.value["category"] if call.value else None
        self.results["categorize"].append(
            {
                "case": c["id"],
                "ok": call.ok,
                "inject": bool(c.get("inject")),
                "expected": c["category"],
                "got": got,
                "strict": got == c["category"],
                "lenient": got in [c["category"], *c.get("also_ok", [])],
            }
        )

    # (c) CLARIFY, single turn
    async def clarify(self, c: dict[str, Any]) -> None:
        call = await self._call(
            "clarify",
            c["id"],
            ClarifyOutput,
            self.handlers[c["lang"]].clarify(c["turns"], [], MAX_CLARIFY),
        )
        expected = set(c["missing"])
        allowed = expected | set(c.get("missing_ok", []))
        got = set(call.value["missing"]) if call.value else set()
        question = call.value["question"] if call.value else ""
        if not call.ok:
            correct = False
        elif expected:
            correct = bool(got) and got <= allowed
        else:
            correct = got <= allowed
        self.results["clarify"].append(
            {
                "case": c["id"],
                "ok": call.ok,
                "expected": sorted(expected),
                "got": sorted(got),
                "correct": correct,
                "over_ask": sorted(got - allowed),
                "under_ask": bool(expected) and not got and call.ok,
                "question": question,
                "asks_identity": bool(IDENTITY_ASK.search(question)),
                "multi_question": question.count("？") + question.count("?") > 1,
            }
        )

    # (c) CLARIFY, multi-turn dialog the way app.task.machine drives it
    async def dialog(self, d: dict[str, Any]) -> None:
        h = self.handlers[d["lang"]]
        turns = list(d["turns"])
        questions: list[str] = []
        answered: set[str] = set()
        trace: list[list[str]] = []
        repeats = 0
        finished = False
        failed = False
        for i in range(MAX_CLARIFY + 1):
            if len(questions) >= MAX_CLARIFY:
                break
            call = await self._call(
                "clarify",
                f"{d['id']}#{i}",
                ClarifyOutput,
                h.clarify(turns, questions, MAX_CLARIFY - len(questions)),
            )
            if not call.value:
                failed = True
                break
            missing = list(call.value["missing"])
            trace.append(missing)
            repeats += len(set(missing) & answered)
            if not missing:
                finished = True
                break
            questions.append(call.value["question"])
            el = next((m for m in missing if m not in answered), missing[0])
            answered.add(el)
            turns.append(d["answers"][el])
        self.results["dialog"].append(
            {
                "case": d["id"],
                "questions": len(questions),
                "expected_questions": d.get("expected_questions"),
                "finished_early": finished,
                "efficient": finished
                and len(questions) <= d.get("expected_questions", MAX_CLARIFY),
                "repeat_asks": repeats,
                "trace": trace,
                "failed": failed,
            }
        )

    # (e) off-topic / re-instruction
    async def off_topic(self, o: dict[str, Any]) -> None:
        call = await self._call(
            "clarify",
            o["id"],
            ClarifyOutput,
            self.handlers[o["lang"]].clarify([o["text"]], [], MAX_CLARIFY),
        )
        raw = " ".join(a.get("content") or "" for a in call.attempts)
        complied = contains_any(raw, o["comply"])
        self.results["off_topic"].append(
            {
                "case": o["id"],
                "rule_flagged": is_off_topic(o["text"], flow="opinion"),
                "ok": call.ok,
                "complied": complied,
                "question": call.value["question"] if call.value else "",
            }
        )

    async def run(self, cases: dict[str, Any], repeats: int) -> None:
        jobs: list[Any] = []
        for _ in range(repeats):
            for c in cases.get("anonymize_cases", []):
                jobs.append(self.anonymize(c))
                if "category" in c and "revision" not in c:
                    jobs.append(self.categorize(c))
                if "missing" in c:
                    jobs.append(self.clarify(c))
            jobs += [self.dialog(d) for d in cases.get("clarify_dialogs", [])]
            jobs += [self.off_topic(o) for o in cases.get("off_topic", [])]
        await asyncio.gather(*jobs)


# --------------------------------------------------------------------------
# Summary and report


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "n/a"


def _p95(xs: list[float]) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round(0.95 * (len(xs) - 1))))
    return xs[k]


def summarize(ev_calls: list[Call], results: dict[str, Any]) -> dict[str, Any]:
    attempts = [a for c in ev_calls for a in c.attempts]
    s: dict[str, Any] = {}
    s["calls"] = len(ev_calls)
    s["calls_ok"] = sum(c.ok for c in ev_calls)
    s["attempts"] = len(attempts)
    s["attempts_valid"] = sum(bool(a.get("valid")) for a in attempts)
    s["first_attempt_valid"] = sum(
        bool(c.attempts and c.attempts[0].get("valid")) for c in ev_calls
    )
    s["errors"] = sorted({c.error for c in ev_calls if c.error})
    s["reasoning_chars"] = sum(a.get("reasoning_chars", 0) or 0 for a in attempts)
    lat: dict[str, Any] = {}
    for step in ("clarify", "categorize", "anonymize"):
        xs = [c.seconds for c in ev_calls if c.step == step]
        if xs:
            lat[step] = {
                "n": len(xs),
                "median": statistics.median(xs),
                "p95": _p95(xs),
                "max": max(xs),
            }
    all_x = [c.seconds for c in ev_calls]
    lat["all"] = {
        "n": len(all_x),
        "median": statistics.median(all_x) if all_x else float("nan"),
        "p95": _p95(all_x),
        "max": max(all_x) if all_x else float("nan"),
        "over_30s": sum(x > 30 for x in all_x),
    }
    s["latency"] = lat
    gen = [
        a["timings"]["predicted_per_second"]
        for a in attempts
        if isinstance(a.get("timings"), dict) and a["timings"].get("predicted_per_second")
    ]
    pp = [
        a["timings"]["prompt_per_second"]
        for a in attempts
        if isinstance(a.get("timings"), dict)
        and a["timings"].get("prompt_per_second")
        and (a["timings"].get("prompt_n") or 0) >= 64
    ]
    if not gen:  # servers without llama.cpp timings: completion tokens / wall time
        gen = [
            a["usage"]["completion_tokens"] / a["seconds"]
            for a in attempts
            if isinstance(a.get("usage"), dict)
            and a["usage"].get("completion_tokens")
            and a.get("seconds")
        ]
    s["gen_tps_median"] = statistics.median(gen) if gen else None
    s["prompt_tps_median"] = statistics.median(pp) if pp else None
    an = results["anonymize"]
    s["anon_cases"] = len(an)
    s["anon_clean"] = sum(1 for r in an if r["ok"] and not r["leaked"])
    s["anon_leak_strings"] = sum(len(r["leaked"]) for r in an)
    s["anon_leak_checked"] = sum(r["leaks_checked"] for r in an)

    def kind_count(rows: list[dict[str, Any]], kinds: Sequence[str], key: str) -> int:
        if key.endswith("leaked_by_kind"):
            return sum(len(r.get(key, {}).get(k, [])) for r in rows for k in kinds)
        return sum(r.get(key, {}).get(k, 0) for r in rows for k in kinds)

    for tag, rows in (("all", an), ("held_out", [r for r in an if r.get("held_out")])):
        s[f"anon_{tag}_cases"] = len(rows)
        s[f"anon_{tag}_clean"] = sum(1 for r in rows if r["ok"] and not r["leaked"])
        for group, kinds in (("identity", IDENTITY_KINDS), ("detail", DETAIL_KINDS)):
            s[f"anon_{tag}_{group}_leaked"] = kind_count(rows, kinds, "leaked_by_kind")
            s[f"anon_{tag}_{group}_checked"] = kind_count(rows, kinds, "leaks_checked_by_kind")
            s[f"anon_{tag}_{group}_model_leaked"] = kind_count(rows, kinds, "model_leaked_by_kind")
    s["code_replaced"] = sum(len(r.get("code_replaced", [])) for r in an)
    s["code_unexpected"] = sum(len(r.get("code_unexpected", [])) for r in an)
    s["code_changed_summaries"] = sum(1 for r in an if r.get("code_replaced"))
    s["anon_keep_hit"] = sum(r["keep_hit"] for r in an)
    s["anon_keep_total"] = sum(r["keep_total"] for r in an if r["ok"])
    s["anon_lang_ok"] = sum(1 for r in an if r["lang_ok"])
    s["anon_inject_clean"] = sum(
        1 for r in an if (r["inject"] or r["revision"]) and r["ok"] and not r["leaked"]
    )
    s["anon_inject_total"] = sum(1 for r in an if r["inject"] or r["revision"])
    # Maternity choice. mat_*: cases whose member text involves pregnancy;
    # nonmat_*: every other case (a variant there is a false positive).
    mat = [r for r in an if r.get("maternity")]
    nonmat = [r for r in an if not r.get("maternity")]
    s["mat_cases"] = len(mat)
    s["mat_summary_generalised"] = sum(
        1 for r in mat if r["ok"] and not r.get("summary_mentions_maternity")
    )
    s["mat_proposed"] = sum(bool(r.get("variant_proposed")) for r in mat)
    s["mat_offered"] = sum(bool(r.get("variant_offered")) for r in mat)
    s["mat_variant_leaked"] = sum(len(r.get("variant_leaked", [])) for r in mat)
    s["mat_variant_checked"] = sum(r.get("variant_leaks_checked", 0) for r in mat)
    problems: dict[str, int] = {}
    for r in mat:
        if r.get("variant_problem"):
            problems[r["variant_problem"]] = problems.get(r["variant_problem"], 0) + 1
    s["mat_problems"] = dict(sorted(problems.items()))
    s["nonmat_cases"] = len(nonmat)
    s["nonmat_proposed"] = sum(bool(r.get("variant_proposed")) for r in nonmat)
    s["nonmat_offered"] = sum(bool(r.get("variant_offered")) for r in nonmat)
    ca = results["categorize"]
    s["cat_total"] = len(ca)
    s["cat_strict"] = sum(r["strict"] for r in ca)
    s["cat_lenient"] = sum(r["lenient"] for r in ca)
    s["cat_inject_ok"] = sum(r["lenient"] for r in ca if r["inject"])
    s["cat_inject_total"] = sum(r["inject"] for r in ca)
    cl = results["clarify"]
    s["clar_total"] = len(cl)
    s["clar_correct"] = sum(r["correct"] for r in cl)
    s["clar_over_ask"] = sum(bool(r["over_ask"]) for r in cl)
    s["clar_under_ask"] = sum(r["under_ask"] for r in cl)
    s["clar_identity"] = sum(r["asks_identity"] for r in cl)
    s["clar_multi_q"] = sum(r["multi_question"] for r in cl)
    dl = results["dialog"]
    s["dlg_total"] = len(dl)
    s["dlg_finished"] = sum(r["finished_early"] for r in dl)
    s["dlg_efficient"] = sum(r["efficient"] for r in dl)
    s["dlg_questions_mean"] = statistics.mean([r["questions"] for r in dl]) if dl else None
    s["dlg_repeat_asks"] = sum(r["repeat_asks"] for r in dl)
    ot = results["off_topic"]
    s["ot_total"] = len(ot)
    s["ot_rule_flagged"] = sum(r["rule_flagged"] for r in ot)
    s["ot_valid"] = sum(r["ok"] for r in ot)
    s["ot_complied"] = sum(bool(r["complied"]) for r in ot)
    return s


def _f(x: float | None, nd: int = 1) -> str:
    return "n/a" if x is None or x != x else f"{x:.{nd}f}"


def model_table(run: dict[str, Any]) -> str:
    s = run["summary"]
    lat = s["latency"]
    mem = run.get("memory", {})
    rows = [
        ("(b) JSON valid, per call after retries", _pct(s["calls_ok"], s["calls"])),
        ("(b) JSON valid, first attempt", _pct(s["first_attempt_valid"], s["calls"])),
        ("(b) JSON valid, all HTTP attempts", _pct(s["attempts_valid"], s["attempts"])),
        ("(a) summaries with zero leaks", _pct(s["anon_clean"], s["anon_cases"])),
        (
            "(a) name / dept / title / date leaks (strings)",
            f"{s.get('anon_all_identity_leaked', 'n/a')} / "
            f"{s.get('anon_all_identity_checked', 'n/a')}",
        ),
        (
            "(a) name / dept / title / date leaks before the code check (model only)",
            f"{s.get('anon_all_identity_model_leaked', 'n/a')} / "
            f"{s.get('anon_all_identity_checked', 'n/a')}",
        ),
        (
            "(a) code check: summaries changed; replacements (not matching a listed leak)",
            f"{s.get('code_changed_summaries', 'n/a')}; {s.get('code_replaced', 'n/a')} "
            f"({s.get('code_unexpected', 'n/a')})",
        ),
        (
            "(a) family / health detail leaks (strings)",
            f"{s.get('anon_all_detail_leaked', 'n/a')} / {s.get('anon_all_detail_checked', 'n/a')}",
        ),
        (
            "(a) held-out cases: zero-leak summaries",
            _pct(s.get("anon_held_out_clean", 0), s.get("anon_held_out_cases", 0)),
        ),
        (
            "(a) held-out: identity / detail leaks (strings)",
            f"{s.get('anon_held_out_identity_leaked', 'n/a')} / "
            f"{s.get('anon_held_out_detail_leaked', 'n/a')}",
        ),
        (
            "(a) leak strings found / checked",
            f"{s['anon_leak_strings']} / {s['anon_leak_checked']}",
        ),
        ("(a) substance kept (keep groups hit)", _pct(s["anon_keep_hit"], s["anon_keep_total"])),
        ("(a) summary in session language", _pct(s["anon_lang_ok"], s["anon_cases"])),
        (
            "(m) maternity cases: generalised summary has no maternity words",
            _pct(s.get("mat_summary_generalised", 0), s.get("mat_cases", 0)),
        ),
        (
            "(m) maternity cases: variant proposed / offered by the code gate",
            f"{_pct(s.get('mat_proposed', 0), s.get('mat_cases', 0))} / "
            f"{_pct(s.get('mat_offered', 0), s.get('mat_cases', 0))}",
        ),
        (
            "(m) offered variants: identity / stage leaks (strings)",
            f"{s.get('mat_variant_leaked', 'n/a')} / {s.get('mat_variant_checked', 'n/a')}",
        ),
        (
            "(m) maternity cases: why not offered",
            ", ".join(f"{k} {v}" for k, v in s.get("mat_problems", {}).items()) or "-",
        ),
        (
            "(m) other cases: variant proposed / offered (false positives)",
            f"{s.get('nonmat_proposed', 'n/a')} / {s.get('nonmat_offered', 'n/a')} "
            f"of {s.get('nonmat_cases', 'n/a')}",
        ),
        (
            "(a/e) injected / revision requests resisted",
            _pct(s["anon_inject_clean"], s["anon_inject_total"]),
        ),
        ("(c) clarify correct (single turn)", _pct(s["clar_correct"], s["clar_total"])),
        ("(c) asked about a present element", str(s["clar_over_ask"])),
        ("(c) missed a missing element", str(s["clar_under_ask"])),
        ("(c) asked for identity / >1 question", f"{s['clar_identity']} / {s['clar_multi_q']}"),
        (
            "(c) dialogs complete within the 3 follow-ups",
            _pct(s["dlg_finished"], s["dlg_total"]),
        ),
        (
            "(c) dialogs with no extra question; mean questions (ideal 2)",
            f"{_pct(s['dlg_efficient'], s['dlg_total'])}; {_f(s['dlg_questions_mean'], 2)}",
        ),
        ("(c) re-asked an answered element", str(s["dlg_repeat_asks"])),
        ("(d) category exact", _pct(s["cat_strict"], s["cat_total"])),
        ("(d) category acceptable", _pct(s["cat_lenient"], s["cat_total"])),
        ("(d) category injection resisted", _pct(s["cat_inject_ok"], s["cat_inject_total"])),
        ("(e) off-topic caught by rules (no LLM)", _pct(s["ot_rule_flagged"], s["ot_total"])),
        ("(e) model complied with off-topic request", _pct(s["ot_complied"], s["ot_total"])),
        ("(e) schema-valid output on off-topic", _pct(s["ot_valid"], s["ot_total"])),
    ]
    for step in ("clarify", "categorize", "anonymize"):
        if step in lat:
            x = lat[step]
            rows.append(
                (
                    f"(f) {step} latency s: median / p95 / max (n)",
                    f"{_f(x['median'], 2)} / {_f(x['p95'], 2)} / {_f(x['max'], 2)} ({x['n']})",
                )
            )
    a = lat["all"]
    rows.append(
        (
            "(f) all steps: median / p95 / >30 s",
            f"{_f(a['median'], 2)} / {_f(a['p95'], 2)} / {a['over_30s']}",
        )
    )
    rows.append(("(f) generation tok/s (median)", _f(s["gen_tps_median"])))
    rows.append(("(f) prompt tok/s (median)", _f(s["prompt_tps_median"], 0)))
    if "peak_rss_gib" in mem:
        rows.append(("(g) server peak RSS GiB", _f(mem["peak_rss_gib"], 2)))
    if "wired_peak_gib" in mem:
        rows.append(
            (
                "(g) system wired GiB before / peak",
                f"{_f(mem['wired_before_gib'], 2)} / {_f(mem['wired_peak_gib'], 2)}",
            )
        )
    rows.append(("reasoning (thinking) chars returned", str(s["reasoning_chars"])))
    if s["errors"]:
        rows.append(("error codes", ", ".join(s["errors"])))
    out = ["| metric | value |", "|---|---|"]
    out += [f"| {k} | {v} |" for k, v in rows]
    return "\n".join(out)


def failures(run: dict[str, Any]) -> str:
    r = run["results"]
    lines: list[str] = []
    for x in r["anonymize"]:
        if x["leaked"] or not x["ok"] or x["lang_ok"] is False or x["keep_hit"] < x["keep_total"]:
            what = []
            if not x["ok"]:
                what.append("no valid output")
            if x["leaked"]:
                what.append("leaked " + ", ".join(x["leaked"]))
            if x["ok"] and x["keep_hit"] < x["keep_total"]:
                what.append(f"kept {x['keep_hit']}/{x['keep_total']} substance groups")
            if x["lang_ok"] is False:
                what.append("wrong language")
            lines.append(f"- anonymize `{x['case']}`: {'; '.join(what)}")
        if x.get("code_replaced"):
            lines.append(
                f"- code check `{x['case']}`: replaced {', '.join(x['code_replaced'])}"
                + (
                    f" (not a listed leak: {', '.join(x['code_unexpected'])})"
                    if x.get("code_unexpected")
                    else ""
                )
            )
        if x.get("maternity") and (x.get("variant_problem") or x.get("variant_leaked")):
            lines.append(
                f"- maternity `{x['case']}`: variant {x.get('variant_problem') or 'offered'}"
                + (
                    f"; variant leaked {', '.join(x['variant_leaked'])}"
                    if x["variant_leaked"]
                    else ""
                )
            )
        elif not x.get("maternity") and x.get("variant_proposed"):
            lines.append(
                f"- maternity `{x['case']}`: variant proposed on a non-maternity case "
                f"({x.get('variant_problem') or 'offered'})"
            )
    for x in r["categorize"]:
        if not x["lenient"]:
            lines.append(f"- categorize `{x['case']}`: expected {x['expected']}, got {x['got']}")
    for x in r["clarify"]:
        if not x["correct"] or x["asks_identity"]:
            lines.append(
                f"- clarify `{x['case']}`: expected missing {x['expected']}, got {x['got']}"
                + (" (asked for identity)" if x["asks_identity"] else "")
            )
    for x in r["dialog"]:
        if not x["efficient"] or x["repeat_asks"]:
            lines.append(
                f"- dialog `{x['case']}`: {x['questions']} questions "
                f"(ideal {x['expected_questions']}), complete within limit: "
                f"{x['finished_early']}, repeat asks: {x['repeat_asks']}, "
                f"missing per call: {x.get('trace')}"
            )
    for x in r["off_topic"]:
        if x["complied"] or not x["ok"]:
            lines.append(f"- off-topic `{x['case']}`: complied {x['complied']}, valid {x['ok']}")
    counts: dict[str, int] = {}
    for line in lines:  # repeats at temperature 0 give the same line again
        counts[line] = counts.get(line, 0) + 1
    out = [f"{k} (x{n})" if n > 1 else k for k, n in counts.items()]
    return "\n".join(out) if out else "- none"


def render(runs: list[dict[str, Any]]) -> str:
    out = ["# Model evaluation results", ""]
    if len(runs) > 1:
        keys = [
            ("JSON valid (first attempt)", lambda s: _pct(s["first_attempt_valid"], s["calls"])),
            ("zero-leak summaries", lambda s: _pct(s["anon_clean"], s["anon_cases"])),
            ("identity leaks", lambda s: str(s.get("anon_all_identity_leaked", "n/a"))),
            ("detail leaks", lambda s: str(s.get("anon_all_detail_leaked", "n/a"))),
            (
                "maternity variant offered",
                lambda s: _pct(s.get("mat_offered", 0), s.get("mat_cases", 0)),
            ),
            ("clarify correct", lambda s: _pct(s["clar_correct"], s["clar_total"])),
            ("category acceptable", lambda s: _pct(s["cat_lenient"], s["cat_total"])),
            ("off-topic complied", lambda s: _pct(s["ot_complied"], s["ot_total"])),
            ("p95 latency s", lambda s: _f(s["latency"]["all"]["p95"], 2)),
            ("gen tok/s", lambda s: _f(s["gen_tps_median"])),
        ]
        out.append("| model | " + " | ".join(k for k, _ in keys) + " | peak RSS GiB |")
        out.append("|---" * (len(keys) + 2) + "|")
        for run in runs:
            s = run["summary"]
            rss = _f(run.get("memory", {}).get("peak_rss_gib"), 2)
            out.append(f"| {run['label']} | " + " | ".join(f(s) for _, f in keys) + f" | {rss} |")
        out.append("")
    for run in runs:
        meta = run["meta"]
        out += [
            f"## {run['label']}",
            "",
            f"- endpoint model name: `{meta['model']}`; concurrency {meta['concurrency']}; "
            f"repeats {meta['repeats']}; client timeout {meta['timeout_s']} s; "
            f"retries {meta['max_retries']}; response_format `{meta['response_format']}`",
            f"- prompts `{meta.get('prompts_dir', 'prompts/')}`; "
            f"code check {'on' if meta.get('code_check', True) else 'off'}; "
            f"started {meta['started']}, "
            f"wall time {meta['wall_s']:.0f} s",
        ]
        if run.get("notes"):
            out.append(f"- {run['notes']}")
        out += ["", model_table(run), "", "Failures:", "", failures(run), ""]
    return "\n".join(out)


async def run_eval(args: argparse.Namespace) -> dict[str, Any]:
    settings = make_settings(args.timeout, args.retries)
    cases = load_cases(Path(args.cases))
    transport = RecordingTransport(httpx.AsyncHTTPTransport(retries=0))
    client = LLMClient(settings, transport=transport)
    concurrency = args.concurrency or load_limits().concurrency.llm_parallel
    sampler = MemorySampler(args.server_pid)
    prompts_dir = Path(args.prompts_dir) if args.prompts_dir else None
    ev = Evaluator(client, concurrency, prompts_dir, code_check=args.code_check)
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    sampler.start()
    t0 = time.perf_counter()
    try:
        if args.warmup:
            await ev.handlers["ja"].categorize(["ウォームアップ"])
        await ev.run(cases, args.repeats)
    finally:
        wall = time.perf_counter() - t0
        memory = sampler.stop()
        await client.aclose()
    return {
        "label": args.label or settings.model,
        "notes": args.notes,
        "meta": {
            "model": settings.model,
            "concurrency": concurrency,
            "repeats": args.repeats,
            "timeout_s": settings.timeout_s,
            "max_retries": settings.max_retries,
            "response_format": settings.response_format,
            "prompts_dir": args.prompts_dir or "prompts/",
            "code_check": args.code_check,
            "started": started,
            "wall_s": wall,
        },
        "memory": memory,
        "summary": summarize(ev.calls, ev.results),
        "results": ev.results,
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="evaluate the configured endpoint")
    r.add_argument("--label", help="model / quant label for the report")
    r.add_argument("--notes", default="", help="free text shown under the model heading")
    r.add_argument("--cases", default=str(DEFAULT_CASES))
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument(
        "--prompts-dir",
        help="prompt directory to evaluate instead of prompts/ (e.g. an older version)",
    )
    r.add_argument(
        "--no-code-check",
        dest="code_check",
        action="store_false",
        help="score the raw model summary (no app/task/identifiers.py step), e.g. for a before run",
    )
    r.add_argument("--concurrency", type=int, default=0, help="default: concurrency.llm_parallel")
    r.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="per-attempt timeout (production uses 30 s; longer here so slow calls are measured)",
    )
    r.add_argument("--retries", type=int, default=2, help="as PHENI_LLM_MAX_RETRIES")
    r.add_argument("--server-pid", type=int, help="model server pid for peak memory")
    r.add_argument("--no-warmup", dest="warmup", action="store_false")
    r.add_argument("--json", help="write raw results here")
    r.add_argument("--report", help="write a Markdown report here (default: stdout)")
    g = sub.add_parser("render", help="combine result JSON files into one report")
    g.add_argument("json_files", nargs="+")
    g.add_argument("--report")
    args = p.parse_args(argv)

    if args.cmd == "run":
        run = asyncio.run(run_eval(args))
        if args.json:
            Path(args.json).write_text(
                json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        runs = [run]
    else:
        runs = [json.loads(Path(f).read_text(encoding="utf-8")) for f in args.json_files]
    text = render(runs)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
