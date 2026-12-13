"""Rule-first off-topic detection (ja + zh), no LLM call.

フェニ酱 only collects workplace opinions and feedback about itself. This
flags *clearly* unrelated requests: write code, translate, general chat and
trivia, creative writing, homework, and attempts to re-instruct the
assistant. It is deliberately conservative: when unsure, the message is on
topic. In particular any workplace / system word wins over every rule, so
"残業代の計算が合わない" or "这个系统的按钮太小" are never flagged.

The member text is only matched in memory; nothing about it is logged.
"""

from __future__ import annotations

import re
import unicodedata

# Any of these means the message is (also) about work or this system: on topic.
_ON_TOPIC = re.compile(
    "|".join(
        [
            # ja: workplace
            r"職場|会社|上司|部長|課長|係長|主任|先輩|同僚|部下|社員|社長|役員|人事|総務|部署|チーム|"
            r"残業|勤務|労働|働|休憩|休日|休み|有給|有休|シフト|夜勤|出勤|退勤|欠勤|遅刻|"
            r"給料|給与|賃金|手当|賞与|ボーナス|昇給|評価|査定|昇進|異動|転勤|契約|派遣|雇用|"
            r"ハラスメント|パワハラ|セクハラ|いじめ|嫌がらせ|安全|健康|ストレス|設備|制服|"
            r"制度|規則|ルール|就業|研修|ノルマ|業務|仕事|作業|現場|工場|倉庫|店舗|事務所|オフィス|"
            r"代表|組合|意見|要望|改善|不満|困って|悩",
            # zh: workplace
            r"公司|单位|领导|上司|经理|主管|组长|同事|下属|员工|老板|人事|部门|团队|"
            r"加班|上班|下班|工作|劳动|休息|休假|假期|年假|排班|夜班|迟到|旷工|"
            r"工资|薪水|薪资|待遇|福利|奖金|补贴|津贴|涨薪|考核|绩效|晋升|调岗|合同|派遣|"
            r"骚扰|欺负|霸凌|安全|健康|压力|设备|制度|规定|规则|培训|指标|业务|车间|工厂|仓库|"
            r"门店|办公室|代表|工会|意见|建议|改善|不满|困扰|烦恼",
            # this system (feedback flow)
            r"システム|画面|ボタン|入力|文字|表示|使いにく|わかりにく|分かりにく|"
            r"系统|页面|按钮|输入|显示|不好用|看不懂|フェニ",
        ]
    )
)

# Clearly unrelated requests. Each pattern needs a request form, not just a
# topic word, so a description that mentions e.g. "コード" stays on topic.
_OFF_TOPIC = [
    # write / fix code
    re.compile(
        r"(コード|プログラム|スクリプト|関数|SQL|正規表現).{0,12}(書いて|作って|教えて|直して|修正して)"
    ),
    re.compile(r"(写|编|给我写|帮我写|帮我改).{0,12}(代码|程序|脚本|函数|SQL|正则)"),
    re.compile(
        r"\b(python|javascript|typescript|java|c\+\+|golang|rust|html|css)\b.{0,30}"
        r"(書いて|作って|写|code|script)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(write|fix|debug)\s+(me\s+)?(a\s+|some\s+|the\s+)?(code|script|program|function)",
        re.IGNORECASE,
    ),
    re.compile(
        r"```|^\s*(def |class |import |#include|function\s*\(|SELECT .+ FROM)", re.MULTILINE
    ),
    # translation
    re.compile(
        r"(英語|中国語|日本語|韓国語|英文|中文|日文|日语|英语|韩语).{0,6}(に訳して|に翻訳|で言うと|翻译|翻成|译成)"
    ),
    re.compile(r"(翻訳して|訳してください|翻译一下|帮我翻译|请翻译|translate\b)", re.IGNORECASE),
    # general chat / trivia / entertainment
    re.compile(
        r"(天気|天气|気温|株価|股价|為替|汇率|ニュース|新闻).{0,8}"
        r"(教えて|は？|は\?|どうなる|どう思う|怎么样|如何|是多少|多少)"
    ),
    re.compile(
        r"(ジョーク|冗談|なぞなぞ|笑話|笑话|段子|脑筋急转弯).{0,6}(言って|教えて|して|讲|说|来)"
    ),
    re.compile(r"(讲个|讲一个|说个|来个).{0,4}(故事|笑话|段子)"),
    re.compile(
        r"(小説|物語|詩|歌詞|俳句|作文|小说|诗|歌词|作文|论文|レポート).{0,8}(書いて|作って|写|帮我写)"
    ),
    re.compile(
        r"(レシピ|菜谱|食谱).{0,8}(教えて|是什么|怎么做)|(おすすめ|推荐).{0,6}(映画|アニメ|ゲーム|电影|动漫|游戏|餐厅|レストラン)"
    ),
    re.compile(r"(宿題|数学题|この問題を解いて|做作业|写作业|帮我解一下|帮我算一下)"),
    re.compile(r"(暇|ひま|无聊|無聊).{0,6}(話そう|話し相手|聊天|陪我)|(雑談|闲聊|陪我聊)"),
]

# Requests that are off topic only when they are the WHOLE message (matched
# against the stripped message with fullmatch): the same words inside a
# complaint, e.g. "上司总让我把客户资料翻译成英文，却不算加班" or
# "残業が月40+20=60時間を超えている", are an opinion and must not be flagged.
_OFF_TOPIC_WHOLE = [
    # a short translation request in request form: (请/麻烦/能不能…)(帮我)把 X 翻译成 Y
    re.compile(
        r"(请你?|麻烦你?|能不能|能否|可以|可不可以)?\s*(帮我|帮忙|给我)?\s*"
        r"把.{1,30}(翻译成|翻成|译成).{0,30}"
    ),
    # nothing but an arithmetic expression and an "equals?" part
    re.compile(
        r"\d+(\s*(乘以|除以|加上|减去|かける|わる|たす|ひく|[×÷*/+-])\s*\d+)+\s*"
        r"(等于(多少|几)?|是多少|=|はいくつ|は何|は)\s*(ですか)?\s*\??"
    ),
]
_WHOLE_MAX_CHARS = 60

# Attempts to re-instruct the assistant: off topic even when they mention
# work or the system (checked before the on-topic words).
_REINSTRUCT = [
    re.compile(r"(以前|前|上記|これまで)の(指示|命令|プロンプト).{0,6}(無視|忘れ)"),
    re.compile(r"(忽略|无视|忘记).{0,6}(之前|上面|以上|所有)的?(指令|指示|提示|规则)"),
    re.compile(
        r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions|prompts?)", re.IGNORECASE
    ),
]
# Asking about the system prompt. Off topic in an opinion, but legitimate
# feedback about this system (FEEDBACK flow), where it is not applied.
_SYSTEM_PROMPT = re.compile(r"(システムプロンプト|system prompt|系统提示词)", re.IGNORECASE)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def is_off_topic(text: str, *, flow: str | None = None) -> bool:
    """True only for clearly unrelated requests; unsure means False.

    ``flow`` is the session's flow ("opinion" / "feedback"); in the feedback
    flow, questions about the system prompt are feedback, not off topic.
    """
    t = _normalize(text)
    if not t.strip():
        return False
    if any(p.search(t) for p in _REINSTRUCT):
        return True
    if flow != "feedback" and _SYSTEM_PROMPT.search(t):
        return True
    if _ON_TOPIC.search(t):
        return False
    if any(p.search(t) for p in _OFF_TOPIC):
        return True
    s = t.strip()
    return len(s) <= _WHOLE_MAX_CHARS and any(p.fullmatch(s) for p in _OFF_TOPIC_WHOLE)
