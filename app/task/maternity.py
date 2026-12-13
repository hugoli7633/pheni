"""Pregnancy / maternity context: the member chooses whether to keep it.

Representative's decision (2026-12): when an opinion involves pregnancy or
prenatal / postnatal care, the anonymised summary generalises it by default
("health reasons requiring medical visits"), and the *member* chooses on the
confirm screen whether to keep the maternity context instead. Keeping it lets
the representative see a maternity-rights issue; generalising it is more
anonymous in a small department.

ANONYMIZE may return a second text, ``maternity_summary``: the same summary
with only the maternity context kept, in generic words. The LLM proposes it;
this module decides, in code, whether it may be offered at all
(:func:`accept_variant`). Anything doubtful means: no choice, the generalised
summary only (the pre-existing behaviour). It never raises and never logs.

The word lists are deliberately broad on the member side (deciding whether
the topic is present at all) and on the summary side (a generalised summary
must not mention the topic). False positives only cost the choice, never
anonymity. They are code constants, like the off-topic rules, and public.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable

# Pregnancy, childbirth, prenatal / postnatal care and nursing, ja + zh.
# Substring match after NFKC. "産" / "生产" alone are too broad (生産 / 生产 =
# production), so only compounds are listed for them.
MATERNITY_TERMS: tuple[str, ...] = (
    # ja
    "妊",  # 妊娠, 妊婦, 妊産婦, 不妊
    "産休",
    "産前",
    "産後",
    "出産",
    "早産",
    "流産",
    "死産",
    "つわり",
    "悪阻",
    "母子手帳",
    "母子健康手帳",
    "母性",  # 母性健康管理
    "授乳",
    "搾乳",
    "マタニティ",
    "お腹の子",
    "おなかの子",
    "お腹の赤ちゃん",
    "おなかの赤ちゃん",
    "身ごも",
    "身重",
    "臨月",
    "予定日",
    # zh
    "孕",  # 怀孕, 孕妇, 孕期, 孕检, 孕吐, 备孕
    "产检",
    "产假",
    "产前",
    "产后",
    "分娩",
    "流产",
    "早产",
    "生孩子",
    "生完孩子",
    "生了孩子",
    "生宝宝",
    "哺乳",
    "喂奶",
    "坐月子",
    "月子",
    "预产期",
    "肚子里的",
)

# Never in the variant: the stage of pregnancy or the due date. Digits are
# and stages are checked relative to the summary (:func:`_adds`).
_FORBIDDEN_IN_VARIANT: tuple[str, ...] = ("予定日", "臨月", "安定期", "预产期", "預產期")
# A stage of pregnancy in words: 妊娠後期 / 孕晚期, or 八か月 / 七个月 / 三十週.
_STAGE_RE = re.compile(
    r"(?:妊娠|孕)(?:初期|中期|後期|末期|早期|晚期|晩期)"
    r"|[一二三四五六七八九十两兩〇零百]+\s*(?:か月|ヶ月|ケ月|カ月|箇月|ヵ月|個月|个月|週|周|月目)"
)
_DIGITS_RE = re.compile(r"\d+")

# The variant is the summary with the maternity context put back: a small
# edit, not a different text. A model that rewrote it from the member's words
# could carry names or departments a word list cannot catch. Measured on
# Gemma 4 26B (docs/model-eval-2026-12.md): real variants change 4-13
# characters with a similarity of 0.86-0.97; a variant copied from the raw
# text changed 47 characters at 0.51.
_MAX_NEW_CHARS = 40
_MIN_SIMILARITY = 0.7


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def mentions_maternity(texts: Iterable[str]) -> bool:
    """True if any text mentions pregnancy / maternity (code-owned word list)."""
    return any(term in _norm(t) for t in texts for term in MATERNITY_TERMS)


def _adds(pattern: re.Pattern[str], variant: str, summary: str) -> bool:
    """The variant has a match of ``pattern`` that the generalised summary does not.

    Relative to the summary: a frequency such as 一周两次 / 月に2回 that is in
    both texts is not maternity detail; a new number or stage is.
    """
    return bool(set(pattern.findall(variant)) - set(pattern.findall(summary)))


def _is_small_edit(variant: str, summary: str) -> bool:
    """At most ``_MAX_NEW_CHARS`` characters of the variant are not in the summary."""
    sm = difflib.SequenceMatcher(None, summary, variant, autojunk=False)
    new = sum(j2 - j1 for tag, _, _, j1, j2 in sm.get_opcodes() if tag in ("insert", "replace"))
    return new <= _MAX_NEW_CHARS and sm.ratio() >= _MIN_SIMILARITY


def variant_problem(
    *, summary: str, variant: str | None, member_texts: Iterable[str], max_chars: int
) -> str | None:
    """Why the variant may not be offered (a short code), or None if it may.

    The engine only uses the yes / no of :func:`accept_variant` and logs
    nothing; the codes are for the evaluation harness (scripts/eval_model.py).
    """
    if variant is None or not variant.strip():
        return "absent"
    variant = variant.strip()
    if variant == summary:
        return "same_as_summary"
    if len(variant) > max_chars:
        return "too_long"
    if not mentions_maternity(member_texts):
        return "not_in_member_text"
    if mentions_maternity([summary]):
        return "summary_not_generalised"
    if not mentions_maternity([variant]):
        return "variant_without_context"
    n, s = _norm(variant), _norm(summary)
    if any(term in n for term in _FORBIDDEN_IN_VARIANT) or _adds(_STAGE_RE, n, s):
        return "stage_or_due_date"
    if _adds(_DIGITS_RE, n, s):
        return "new_number"
    if not _is_small_edit(variant, summary):
        return "not_an_edit_of_summary"
    return None


def accept_variant(
    *, summary: str, variant: str | None, member_texts: Iterable[str], max_chars: int
) -> str | None:
    """The maternity variant to offer, or None (then only ``summary`` is shown).

    Offered only when all of these hold (:func:`variant_problem`):

    * the member's own text mentions pregnancy / maternity (the LLM cannot
      invent the topic);
    * the generalised summary does *not* (otherwise there is nothing to
      choose: the default would not be generalised);
    * the variant does, and is different from the summary;
    * the variant names no stage of pregnancy or due date and contains no
      number the generalised summary does not (no week, month, date, count);
    * the variant is a small edit of the summary, not a rewrite.
    """
    texts = list(member_texts)
    problem = variant_problem(
        summary=summary, variant=variant, member_texts=texts, max_chars=max_chars
    )
    if problem is not None or variant is None:
        return None
    return variant.strip()
