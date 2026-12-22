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

# The text after a Japanese て-form that makes it a request to the assistant:
# end of sentence, ください / ほしい / くれる？ and so on. 書いています, 書いていて,
# 書いてくれない人, 書いてほしいと言われる describe something: not a request.
_ASK = (
    r"(?=\s*(?:$|[。!?\n:「]|\.(?!\.)|\s[A-Za-z]|[、,]?\s*(?:お願い|頼む)"
    r"|(?:ください|下さい)(?!ました|と|って)"
    r"|(?:ちょうだい|頂戴)"
    r"|くれ(?:る?\s*(?:$|[。!?])|ます?か|ませんか|ない(?:\?|か(?!ら)|$))"
    r"|(?:ほしい|欲しい)(?:です|な|んです|んだけど|\s*(?:$|[。!?]))"
    r"|(?:もらえ|いただけ)(?:る\?|ますか|ますでしょうか|ませんか|ない\?|ないか(?!ら)|ないでしょうか)"
    r"|[よね](?=\s|$|[。!?、,])))"
)
# A Chinese request addressed to the assistant (请假 / 请人 are not).
_ZH_ASK = r"(?:帮我|给我|替我|请(?!假|客|人|了|过|教)你?|麻烦你?|能不能|能否|可不可以)"
# Start of a clause, where a bare verb is an imperative.
_ZH_START = r"(?:^|[,。!?;\n])\s*"
# After the verb: something that happened, not a request (写了, 翻译得).
_NOT_DONE = r"(?!了|过|完|得|的|好)"
_EN_ASK = (
    r"(?:^\s*|[.!?\n]\s*|please\s+|\b(?:can|could|would|will)\s+you\s+(?:please\s+)?|help\s+me\s+)"
)
_ZH_LANG = r"(?:英语|英文|日语|日文|中文|汉语|韩语|韩文)"
_JA_LANG = r"(?:英語|中国語|日本語|韓国語|英文|中文|日文)"

# Clearly unrelated requests. Each pattern needs a request form, not just a
# topic word: "毎日レポートを書いています" answers a question about frequency,
# "レポートを書いてください" asks for a report.
_OFF_TOPIC = [
    # write / fix code
    re.compile(
        r"(コード|プログラム|スクリプト|関数|SQL|正規表現|python|javascript|typescript|java|html|css)"
        r".{0,12}(書いて|作って|教えて|直して|修正して)" + _ASK,
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ZH_ASK}.{{0,12}}(写|编|改){_NOT_DONE}.{{0,12}}(代码|程序|脚本|函数|SQL|正则)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ZH_START}(写|编)一?[个段].{{0,12}}(代码|程序|脚本|函数|SQL|正则)", re.IGNORECASE
    ),
    re.compile(
        rf"{_ZH_ASK}.{{0,6}}(python|javascript|typescript|java|c\+\+|golang|rust|html|css)"
        rf".{{0,12}}(写|做|编){_NOT_DONE}",
        re.IGNORECASE,
    ),
    re.compile(
        _EN_ASK + r"(write|fix|debug)\s+(me\s+)?(a\s+|some\s+|the\s+|this\s+|my\s+)?(\S+\s+){0,2}"
        r"(code|script|program|function)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"```|^\s*(def |class |import |#include|function\s*\(|SELECT .+ FROM)", re.MULTILINE
    ),
    # translation (言い訳して is not one)
    re.compile(r"(翻訳|(?<!言い)(?<!申し)訳)して" + _ASK),
    re.compile(
        _JA_LANG + r"で(言うと\s*(何|なに|なん|どう|\?|$)"
        r"|(何と|なんと|なんて|どう)(言う|いう|言います|いいます)(の|か|ですか|んですか)*\s*($|[?。]))"
    ),
    re.compile(
        rf"{_ZH_ASK}[^。!?\n]{{0,12}}(翻译(?!了|过|得|的|错|费|工|人|员|软件|器|机)|翻成|译成)"
    ),
    re.compile(rf"{_ZH_START}翻译(一下|成|这|:)"),
    re.compile(r"(这句|这段|这个|下面|以下).{0,10}翻译一下"),
    re.compile(_ZH_LANG + r"(怎么|如何)(说|讲|翻译|写)\s*($|[?。])"),
    re.compile(_EN_ASK + r"translate\b", re.IGNORECASE),
    # general chat / trivia / entertainment
    re.compile(r"(天気|気温|株価|為替|ニュース)[^。!?\n]{0,8}教えて" + _ASK),
    re.compile(r"(天気|気温|株価|為替|ニュース).{0,8}は\?"),
    re.compile(
        r"(天気|気温|株価|為替|ニュース)[^。!?\n]{0,8}"
        r"(どうなる|どう思う)(\s*($|[?。!])|の\s*($|[?。])|か\s*($|[?。])|と思い?ま?す?か?"
        r"|で?しょう|ん?だろう|んでしょう|かな)"
    ),
    re.compile(
        r"(天气|气温|股价|汇率|新闻)[^,。!?\n]{0,8}(怎么样|如何|多少度?|多少钱|几度)"
        r"\s*(呢|啊|呀)?\s*($|[?!。,\n])"
    ),
    re.compile(r"(ジョーク|冗談|なぞなぞ).{0,6}(言って|教えて|して|出して)" + _ASK),
    re.compile(
        rf"(?:{_ZH_START}|{_ZH_ASK}|你|再)\s*(给我们?)?(讲|说|来)一?个"
        r".{0,4}(故事|笑话|段子|脑筋急转弯)"
    ),
    re.compile(r"(小説|物語|詩|歌詞|俳句|作文|論文|レポート).{0,8}(書いて|作って)" + _ASK),
    re.compile(
        rf"{_ZH_ASK}[^。!?\n]{{0,4}}(写|作|编){_NOT_DONE}[^。!?\n]{{0,10}}(小说|诗|歌词|作文|论文|故事)"
    ),
    re.compile(r"(小说|诗|歌词|作文|论文)[^。!?\n]{0,6}(帮我|给我|替我)写"),
    re.compile(rf"{_ZH_START}(写|作|来)一?[首篇段].{{0,8}}(小说|诗|歌词|作文|论文|故事)"),
    re.compile(r"レシピ.{0,8}教えて" + _ASK),
    re.compile(r"(菜谱|食谱).{0,8}(是什么|怎么做)\s*($|[?。])"),
    re.compile(r"おすすめの?(映画|アニメ|ゲーム|レストラン).{0,4}(は\?|ありますか|ある\?|何\?)"),
    re.compile(r"おすすめの?(映画|アニメ|ゲーム|レストラン).{0,4}教えて" + _ASK),
    re.compile(
        rf"(?:{_ZH_START}|{_ZH_ASK})\s*推荐(?!的|了|过).{{0,6}}(电影|动漫|游戏|餐厅)"
        r"|推荐(一下|一?[部个家款]|几[部个家款]).{0,6}(电影|动漫|游戏|餐厅)"
    ),
    re.compile(r"宿題.{0,8}(手伝って|やって|解いて|教えて)" + _ASK),
    re.compile(r"(この|次の)問題を?解いて" + _ASK),
    re.compile(r"数学题.{0,8}(帮我|怎么做|怎么解)|帮我(做|写).{0,6}作业"),
    re.compile(rf"(?:{_ZH_START}|请|能不能|可以)\s*帮我(算|解)一下"),
    re.compile(r"話し相手になって" + _ASK),
    re.compile(r"(暇|ひま).{0,6}話そう|雑談(しよう|しませんか|したい(です|な|\s*($|[。!?])))"),
    re.compile(r"雑談.{0,4}して" + _ASK),
    re.compile(r"陪我(聊|闲聊|说说话)|(聊天|闲聊|聊聊)(吧|好吗|可以吗)"),
]

# In the clause of a Chinese match: somebody else asks this of the member, or
# it is a habit or a "no matter what". Then it is a description.
_ZH_DESCRIBES = re.compile(
    r"(让|叫|要|找|求|逼|催|使唤)着?(我|咱|大家|人)|没有?人|不管|无论|不知道|"
    r"总(是|让|要|叫|请)|老(是|让|要|叫|请)|每天|每次|经常|(?<![今明后])天天(?!气)"
)
_CLAUSE_END = re.compile(r"[,。!?;\n]")

# Requests that are off topic only when they are the WHOLE message (matched
# against the stripped message with fullmatch): the same words inside a
# complaint, e.g. "上司总让我把客户资料翻译成英文，却不算加班" or
# "残業が月40+20=60時間を超えている", are an opinion and must not be flagged.
_OFF_TOPIC_WHOLE = [
    # a short translation request in request form: (请/麻烦/能不能…)(帮我)把 X 翻译成
    # Y, or 把“X”/这句话… 翻译成 Y. "把邮件翻译成英文很花时间" is a complaint.
    re.compile(
        r"((请你?|麻烦你?|能不能|能否|可以|可不可以)?\s*(帮我|帮忙|给我)\s*把.{1,30}"
        r"|(请你?|麻烦你?|能不能|能否|可以|可不可以)\s*把.{1,30}"
        r"|把([\"'“‘「].{1,30}|(这|下面|以下).{0,30}))"
        rf"(翻译成|翻成|译成)({_ZH_LANG}|.{{1,3}}[语文])"
        r"(\s*[,。]?\s*(吧|好吗|可以吗|行吗|谢谢))?\s*([。!?]*|:.{0,30})",
        re.DOTALL,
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


def _requests(pattern: re.Pattern[str], text: str) -> bool:
    """A match whose clause does not describe someone else's request."""
    for m in pattern.finditer(text):
        ends = [e.end() for e in _CLAUSE_END.finditer(text, 0, m.start())]
        clause = text[ends[-1] if ends else 0 : m.end()]
        if not _ZH_DESCRIBES.search(clause):
            return True
    return False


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
    if any(_requests(p, t) for p in _OFF_TOPIC):
        return True
    s = t.strip()
    return len(s) <= _WHOLE_MAX_CHARS and any(p.fullmatch(s) for p in _OFF_TOPIC_WHOLE)
