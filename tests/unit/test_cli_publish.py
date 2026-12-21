"""Unit tests for ``pheni publish`` — the monthly public report (PROJECT_SPEC §7)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from app.config import Settings
from app.storage.submit_hook import TICKET_DB_NAME
from app.storage.tickets import TicketIndex
from cli.main import main

REPO_ROOT = Path(__file__).resolve().parents[2]
TICKET_IDS = [
    "AAAA-0000-0001",
    "BBBB-0000-0002",
    "CCCC-0000-0003",
    "DDDD-0000-0004",
    "EEEE-0000-0005",
    "FFFF-0000-0006",
]
# Statuses chosen to cover the suppression boundary: 0, 1, 2 and 3.
STATUS_PLAN = {
    "AAAA-0000-0001": "discussing",  # discussing: 1 -> suppressed
    "BBBB-0000-0002": "submitted_to_company",  # submitted: 2 -> suppressed
    "CCCC-0000-0003": "submitted_to_company",
    "DDDD-0000-0004": "answered",  # answered: 3 -> shown as 3
    "EEEE-0000-0005": "answered",
    "FFFF-0000-0006": "answered",
}
MONTH = "2026-05"


@pytest.fixture()
def data_dir(tmp_path):
    path = tmp_path / "data"
    path.mkdir()
    index = TicketIndex(path / TICKET_DB_NAME)
    for ticket_id in TICKET_IDS:
        index.create(ticket_id)
        index.set_status(ticket_id, STATUS_PLAN[ticket_id])
    index.close()
    return path


def _argv(data_dir, out, *rest):
    return ["publish", "--data-dir", str(data_dir), "--month", MONTH, "--out", str(out), *rest]


def test_counts_and_small_count_suppression(data_dir, tmp_path, capsys):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    # 0 shows as 0, 1 and 2 are suppressed, 3 is shown.
    assert "受付済み: 0" in text  # received has none
    assert "完了: 0" in text  # closed has none
    assert "検討中: 3件未満" in text  # discussing: 2
    assert "会社に提出済み: 3件未満" in text  # submitted: 2
    assert "会社から回答あり: 3" in text  # answered: 3
    assert "已受理: 0" in text
    assert "已关闭: 0" in text
    assert "讨论中: 少于3件" in text
    assert "已提交公司: 少于3件" in text
    assert "公司已回复: 3" in text
    # The raw small numbers must never leak through.
    assert "検討中: 2" not in text
    assert "讨论中: 2" not in text
    capsys.readouterr()


def test_both_languages_present(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    assert "フェニ酱 月次レポート" in text
    assert "フェニ酱 月度报告" in text
    ja_pos = text.index("現在の状況")
    zh_pos = text.index("当前状况")
    assert ja_pos < zh_pos  # Japanese section first, then Chinese
    assert "データの取り扱いについて" in text
    assert "数据的处理方式" in text


def test_data_handling_states_the_exceptions_in_both_languages(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    ja, zh = text.split("## データの取り扱いについて")[1].split("## 数据的处理方式")
    # Published feedback is public and not encrypted; a summary the member
    # wrote in degraded mode is not anonymised automatically.
    assert "2026年12月" in ja and "暗号化せずに GitHub の公開 issue" in ja
    assert "自動の匿名化は行われません" in ja
    assert "2026 年 12 月" in zh and "不加密，作为 GitHub 的公开 issue" in zh
    assert "不经过自动匿名化" in zh
    # The same word for the number as the pages use.
    assert "票号" not in text and "票號" not in text
    assert "受付番号" in ja and "受理编号" in zh


def test_member_guide_states_the_real_timeouts():
    s = Settings()
    idle, longest = int(s.session_idle_ttl_s // 60), int(s.session_max_age_s // 60)
    guide = (REPO_ROOT / "docs" / "for-members.md").read_text(encoding="utf-8")
    assert f"最後の送信から{idle}分間" in guide and f"開始から{longest}分" in guide
    assert f"距上次提交{idle}分钟" in guide and f"从开始起满{longest}分钟" in guide


def test_no_ticket_id_hash_or_fine_dates(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    for ticket_id in TICKET_IDS:
        assert ticket_id not in text
        assert hashlib.sha256(ticket_id.encode("utf-8")).hexdigest() not in text
    # No date finer than the month anywhere in the report.
    assert not re.search(r"\d{4}-\d{2}-\d{2}", text)
    assert MONTH in text


def test_creation_month_unknowable_is_stated(data_dir, tmp_path):
    # The index stores updated_at (date only) and no created_at, so the report
    # must say so instead of inventing a per-month count.
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    assert "特定できません" in text
    assert "无法确定" in text


def test_topics_rendering(data_dir, tmp_path):
    topics = tmp_path / "topics.yaml"
    topics.write_text(
        "topics:\n"
        "  - title_ja: 画面の読み上げ\n"
        "    title_zh: 屏幕朗读\n"
        "    status: 会社と調整中\n"
        "    note_ja: 来週までに返答予定\n"
        "    note_zh: 下周前答复\n",
        encoding="utf-8",
    )
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out, "--topics", str(topics))) == 0
    text = out.read_text(encoding="utf-8")
    assert "画面の読み上げ" in text
    assert "屏幕朗读" in text
    assert "会社と調整中" in text
    assert "来週までに返答予定" in text
    assert "下周前答复" in text


def test_topics_without_file_says_none(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    text = out.read_text(encoding="utf-8")
    assert "今月特別なテーマはありません" in text
    assert "本月没有特别议题" in text


@pytest.mark.parametrize(
    "content, expected",
    [
        ("topics:\n  - title_ja: だけ\n", "title_zh"),  # missing required field
        ("topics:\n  - title_ja: ''\n    title_zh: x\n    status: y\n", "title_ja"),  # empty
        ("topics:\n  - title_ja: 1\n    title_zh: x\n    status: y\n", "title_ja"),  # wrong type
        ("topics: 3\n", "topics"),  # wrong shape
    ],
)
def test_malformed_topics_exit_2_with_field(data_dir, tmp_path, content, expected, capsys):
    topics = tmp_path / "bad.yaml"
    topics.write_text(content, encoding="utf-8")
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out, "--topics", str(topics))) == 2
    assert expected in capsys.readouterr().err  # the offending field is named
    assert not out.exists()  # nothing written on error


def test_broken_yaml_exit_2(data_dir, tmp_path):
    topics = tmp_path / "broken.yaml"
    topics.write_text("topics: [unclosed\n", encoding="utf-8")
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out, "--topics", str(topics))) == 2
    assert not out.exists()


def test_out_is_never_overwritten(data_dir, tmp_path, capsys):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out)) == 0
    first = out.read_text(encoding="utf-8")
    assert main(_argv(data_dir, out)) == 2  # O_EXCL refuses to overwrite
    assert out.read_text(encoding="utf-8") == first
    assert "refusing to overwrite" in capsys.readouterr().err


def test_default_out_name(data_dir, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["publish", "--data-dir", str(data_dir), "--month", MONTH]) == 0
    assert (tmp_path / f"publish-{MONTH}.md").is_file()


def test_readonly_db_not_modified(data_dir):
    db = data_dir / TICKET_DB_NAME
    before = db.read_bytes()
    assert (
        main(
            [
                "publish",
                "--data-dir",
                str(data_dir),
                "--month",
                MONTH,
                "--out",
                str(data_dir.parent / "r.md"),
            ]
        )
        == 0
    )
    assert db.read_bytes() == before


def test_commit_optional(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert main(_argv(data_dir, out, "--commit", "abc1234")) == 0
    text = out.read_text(encoding="utf-8")
    assert "abc1234" in text
    out2 = tmp_path / "report2.md"
    assert main(_argv(data_dir, out2)) == 0
    text2 = out2.read_text(encoding="utf-8")
    assert "abc1234" not in text2
    assert "現在のデプロイコミット" not in text2
    assert "当前部署 commit" not in text2


def test_invalid_month_and_commit_exit_2(data_dir, tmp_path):
    out = tmp_path / "report.md"
    assert (
        main(["publish", "--data-dir", str(data_dir), "--month", "2026-5", "--out", str(out)]) == 2
    )
    assert main(_argv(data_dir, out, "--commit", "zzz")) == 2
    assert not out.exists()


def test_missing_db_exit_2(tmp_path):
    assert (
        main(
            [
                "publish",
                "--data-dir",
                str(tmp_path / "nope"),
                "--month",
                MONTH,
                "--out",
                str(tmp_path / "r.md"),
            ]
        )
        == 2
    )
