"""Docs must not drift away from the code (README.md, README.zh.md,
docs/handover.md, deploy/README.md).

Regression guard for the documentation refresh: it pins facts that had gone
stale — the project status line, the Guard state, the number of CI jobs, the
UI vocabulary of README.zh.md (受理编号 / 社员), the launchd-managed LLM job,
the decided FileVault option, the maintenance-page 503 rule and the access
code requirement at production startup. When one of these changes on purpose,
update both the docs and this file together.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


# Strings that went stale and must not come back, per file.
STALE = {
    "README.md": [
        "Status: **P1**",
        "guard harness; P0:",  # layout phase markers
        "state machine (P1)",
        "per-state prompts (P1)",
        "offline tools (P3)",
        "(P2); P1 allows everything",
        "runs three jobs",
        "`draft` follows the same subcommand structure later",
    ],
    "README.zh.md": [
        "状态：**P1**",
        "guard harness; P0:",  # the zh file keeps the English layout block
        "state machine (P1)",
        "per-state prompts (P1)",
        "offline tools (P3)",
        "P1 放行一切",
        "运行三个 job",
        "`draft` 之后会沿用",
        "工单",  # the UI says 受理编号 (app/web/locales/zh.yaml)
        "成员",  # the UI / PROJECT_SPEC say 社员
    ],
    "docs/handover.md": [
        "不受 launchd 管理",  # com.pheni.llm is a LaunchAgent
        "11434",  # the env example must match deploy/macos/README.md
        "qwen2.5:7b-instruct",  # same
        "两个选项，由代表决定",  # FileVault: option (b) is decided
        "直到有人解锁 Mac",  # obsolete once FileVault is off
        "或应用返回 502/503/504",  # the app's own 503 passes through Caddy
        "应用挂了（502/503/504）",  # same
        "API vs 手动粘贴",  # decided: API (pheni draft)
        "## 附：待补充",
    ],
    "deploy/README.md": [
        "the app answers `502` / `503` / `504`",  # same 503 rule
    ],
}

# Facts that must be present, per file.
REQUIRED = {
    "README.md": [
        "five jobs",
        "privacy-scope",
        "`e2e`",
        "GuardChain",
        "refuses to start without a configured access code",
    ],
    "README.zh.md": [
        "五个 job",
        "privacy-scope",
        "`e2e`",
        "GuardChain",
        "没有配置好的访问码",
        "受理编号",
        "社员",
    ],
    "docs/handover.md": [
        "PHENI_LLM_MODEL_PATH",  # run-llm.sh refuses without it
        "com.pheni.llm",
        "kickstart -k gui/$(id -u)/com.pheni.llm",
        "kickstart -k gui/$(id -u)/com.pheni.upload",
        "llm.log",
        "upload.log",
        "关闭 FileVault 并启用自动登录",
        "已确定事项",
    ],
    "deploy/README.md": [
        "passes through",  # app statuses (busy 503) are not replaced
    ],
}


def test_no_stale_phrases():
    missing = [
        f"{name}: {phrase!r}"
        for name, phrases in STALE.items()
        for phrase in phrases
        if phrase in _read(name)
    ]
    assert missing == [], f"stale phrases found: {missing}"


def test_required_phrases_present():
    missing = [
        f"{name}: {phrase!r}"
        for name, phrases in REQUIRED.items()
        for phrase in phrases
        if phrase not in _read(name)
    ]
    assert missing == [], f"missing phrases: {missing}"


def _layout_block(text: str) -> str:
    """The fenced block right after the Layout / 目录结构 heading."""
    match = re.search(r"^## (?:Layout|目录结构)\n+```\n(.*?)```", text, re.DOTALL | re.MULTILINE)
    assert match is not None, "layout block not found"
    return match.group(1)


def test_readme_layout_blocks_match():
    """The zh file keeps the English layout block verbatim; they must not drift."""
    assert _layout_block(_read("README.md")) == _layout_block(_read("README.zh.md"))
