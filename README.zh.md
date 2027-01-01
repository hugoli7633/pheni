# フェニ酱

本文为 [README.md](README.md) 的中文译本，如有出入以英文版为准。

面向劳动者过半数代表的隐私优先受理助手。
社员匿名描述问题；フェニ酱 帮助将其整理成一份脱敏摘要，
经社员确认后才会保存。

- 需求文档：[PROJECT_SPEC.md](PROJECT_SPEC.md)
- 贡献者与 agent 的规则：[CLAUDE.md](CLAUDE.md)
- 状态：**P0–P4 已全部实现**（状态机、带 Guard 的 Web UI、访问受限的存储、受理编号、代表 CLI、反馈 → 公开 GitHub issue）

## 隐私约束（由 `tests/privacy/` 强制执行）

1. 不记录身份：不登录，不存姓名/邮箱。IP 只以内存中的 HMAC 形式存在，使用每日轮换的随机盐值。
2. 原始对话只存在于进程内存中，并在会话结束、空闲超时、最大存活时间和关停时被清除。
3. 日志只包含事件类型、耗时和错误码。访问日志（access log）是关闭的，反向代理自己的错误信息也去掉了客户端地址。
4. 只保存经社员确认的脱敏摘要：明文，字段固定，只带日期（日本时间），放在仅所有者可读的文件里（目录 0700、文件 0600），直到移到代表的 Google Drive。原始对话、未确认的草稿、未经本地 LLM 脱敏的文字、身份信息和具体时刻从不写入磁盘。服务器没有整盘加密：能登录服务器的管理员可以读到已确认的摘要，这一点已如实告知社员。对系统的反馈（kind=feedback，2026-12-16 所有者决定，见 [PROJECT_SPEC §1](PROJECT_SPEC.md)）经本地 LLM 脱敏，社员在确认页被告知会公开并确认后，作为公开 GitHub issue 发布（标签 `member-feedback`），只含确认后的脱敏文本及其语言。
5. 聊天服务不调用任何外部 AI；其唯一的出站流量是所配置的本地 OpenAI 兼容 endpoint。例外（见 [PROJECT_SPEC §1](PROJECT_SPEC.md)）：作为公开 GitHub issue 发布的系统反馈是公开的，维护者和 coding AI 可能阅读；聊天服务本身仍不调用任何外部 AI，其唯一的另一处出站流量是 GitHub API，只用于发布这些 issue。
6. 每个页面都显示已部署的 commit hash。

## 目录结构

```
app/
  config.py        settings from env vars
  logs.py          privacy log filter (event / duration_ms / error_code only)
  version.py       deployed commit hash
  guard/           guard harness: access code, rate limits, circuit breaker, off-topic checks
  task/            state machine; in-memory session store
  llm/             OpenAI-compatible client, egress allowlist, input wrapping
  storage/         opinion outbox (owner-only files), ticket index, submit hook, feedback-issue queue, GitHub issues client
  web/             FastAPI + Jinja2 + HTMX pages; locales/ (UI text), static/ (vendored htmx)
scripts/           dev_run.sh, model evaluation, privacy PR scope check
prompts/           public per-state prompts
config/            limits / categories / announcements tables
cli/               representative's offline tools
deploy/            caddy (no access log), macos, linux (systemd), edge (self-hosted entry)
tests/privacy/     privacy constraint tests (protected, see CLAUDE.md)
tests/unit/        everything else
docs/              handover and member-facing docs
```

## 运行

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)（也可以用 pip，见下文）。

```sh
uv sync
cp .env.example .env            # then edit; or export the variables
set -a; . ./.env; set +a
uv run python -m app            # http://127.0.0.1:8000  (GET /healthz)
```

LLM endpoint 必须是本机或私有主机（`127.0.0.1`、局域网、Docker
服务名、tailnet）。托管的 AI API 会被拒绝。公网主机上自建的模型
服务器需要设置 `PHENI_LLM_ALLOW_REMOTE=1`。

不使用 uv：

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e . pytest ruff
python -m app
```

## 完整的本地流程（开发）

下面的所有内容都只在你自己的机器上进行。

1. 启动一个本地的 OpenAI 兼容模型服务器，例如 Ollama
   （`ollama serve`、`ollama pull qwen2.5:7b-instruct`），并在 `.env` 中让
   应用指向它（`PHENI_LLM_BASE_URL`、`PHENI_LLM_MODEL`）。如果你的服务器
   不支持 `response_format: json_schema`，设置
   `PHENI_LLM_RESPONSE_FORMAT=json_object`。
2. 运行应用（127.0.0.1 上的纯 HTTP，因此 cookie 的 Secure 标志是关闭的；
   数据写入 `data/dev/`）：

   ```sh
   scripts/dev_run.sh                  # http://127.0.0.1:8000/
   ```
   不想写入磁盘时：`PHENI_DEV_FAKE_STORAGE=1 scripts/dev_run.sh` 会把提交
   保存在内存中，并显示黄色的 DEV 横幅。
3. 在浏览器中：「意見を伝える」→ 描述一件事 → 回答追问 → 查看脱敏摘要
   （可以试试带备注的「修正する」）→ 「この内容で送信する」→ 记下受理编号。
   然后用「進捗を確認する」输入该编号会显示 受付済み。流程中途停掉模型
   服务器，可以看到刚输入的文字被还给你；连续失败三次后，会暂停受理。
4. 检查保存了什么：`data/dev/outbox/<uuid>.json`（权限 0600，文件时间为 0 点）正好包含
   `{"schema", "ticket", "kind", "category", "summary", "lang", "date"}`，没有任何社员
   逐字输入的内容；`data/dev/tickets.sqlite3` 只有受理编号哈希 → 状态、日期。
5. 清理：`rm -rf data/dev`。

生产环境在 Caddy 之后以 HTTPS 运行 `python -m app`，使用
`PHENI_COOKIE_SECURE=1`（默认值）；没有配置好的访问码
（`PHENI_DATA_DIR/access_code.json`，见 `docs/handover.md` §4.8）时会拒绝启动。

社员通过 Tailscale Funnel 访问；也可以另外启用一个使用自己域名的自建入口：一台只转发 TCP、
无法解密的小服务器（[deploy/edge/README.md](deploy/edge/README.md)）。两种方式的 TLS 都在 Mac mini 上终结。
要改在 Linux 服务器上运行，见 [deploy/linux/README.md](deploy/linux/README.md)。

### Web 层说明

- 页面由服务端渲染（Jinja2），没有 JavaScript 也能工作；htmx 2.0.4
  （内置副本，SRI 锁定，见 `app/web/static/VENDOR.md`）只替换 `<main>`。
  htmx 的历史缓存是关闭的，因此不会有页面快照进入 `localStorage`。
- Session id 存放在 `HttpOnly; SameSite=Strict; Secure` 的 cookie 中，
  只在社员选定选项后才设置。每个 POST 都会检查同源
  （`Sec-Fetch-Site` / `Origin`）并携带 HMAC CSRF token。响应为
  `Cache-Control: no-store`，并带严格的 CSP（仅 `'self'`）。
- 双语（日语 / 简体中文）：社员在开始页选择语言（默认取
  `Accept-Language`，否则取 `PHENI_LANG`）。该选择保存在内存会话中；在
  会话存在之前，按下切换按钮会设置一个只含 `ja` 或 `zh` 的 `pheni_lang`
  cookie。UI 文案在 `app/web/locales/{ja,zh}.yaml`（键相同，有测试检查），
  提示词在 `prompts/`（ja）和 `prompts/zh/`。保存的摘要是社员所选的语言，
  提交 JSON 中以 `lang` 记录。
- Guard（访问码、限流、熔断器）在 `app/web/guard_hook.py` 处接入：
  `python -m app` 使用真实的 Guard 链（`app.guard.GuardChain`）；
  `AllowAll` 只用于测试。

## 代表 CLI

代表的离线工具（PROJECT_SPEC §7）安装为 `pheni`。
目前有 `summarize`、`draft`、`ticket` 和 `publish` 命令。

### `pheni summarize` —— 用本地 LLM 把摘要聚类成主题

在代表本人的电脑上运行。读取你自己用 rclone 从 Google Drive 同步下来的意见文件
（`<uuid>.json`；本命令不会调用 rclone），请求**本地** LLM（与聊天
服务相同的 `PHENI_LLM_BASE_URL` / `PHENI_LLM_MODEL` / `PHENI_LLM_API_KEY`
配置和出站白名单——绝不调用托管 AI）按类别把近似重复的意见合并成主题。
每次调用至多 20 条摘要一批；返回的受理编号会与输入校验，计数据此重新
计算。如果 LLM 不可用或返回非法 JSON，报告会优雅降级：该类别照常列出
但不含主题，并标记 `(LLM unavailable: themes not generated)`。

目录中的每个文件都必须是一条完整的意见，字段不多也不少。否则命令会列出每个有问题的文件
和原因，并且不生成报告，这样不会悄悄漏掉意见。隐藏文件和 Markdown 文件会被略过。

```sh
# Outside the repo, owner-only: these files are plaintext.
mkdir -p ~/pheni-work && chmod 700 ~/pheni-work
rclone sync gdrive:pheni-outbox ~/pheni-work/inbox
pheni summarize --in ~/pheni-work/inbox --out ~/pheni-work/summary_report.md
#   --lang zh for a Chinese report
```

`--out` 默认为 `<in>/summary_report.md`，以 0600 权限和 `O_EXCL` 创建
（已存在的文件绝不会被覆盖）；不要放在同步目录里，否则会被下一次 `rclone sync` 删除。stdout 只输出输出路径和总计——绝不输出
摘要正文。退出码：0 成功（包括 LLM 不可用时的回退），2 用法/数据错误
（目录缺失或为空、有文件不是有效的意见、`--out` 已存在）。用完后，删除同步下来的副本
和报告。

### `pheni draft` —— 用 Claude 起草议程项 / 意见书

项目**唯一**调用托管 AI 的地方（PROJECT_SPEC §1.5、§7）：它运行在代表
本人的电脑上，用普通的 `httpx` 把脱敏摘要报告发给 Anthropic Messages API
（按量付费）。没有安装任何 AI SDK，`app/` 中也没有任何代码导入它，因此
聊天服务仍然无法触及托管 AI（`tests/unit/test_cli_draft.py`、
`tests/privacy/test_c5_no_external_ai.py`）。

原始的 `summary_report.md` 总会列出受理编号，所以先做一份可分享的副本，
读完后再从该副本起草：

```sh
pheni draft --prepare --in ~/pheni-work/summary_report.md
#   -> summary_report.share.md (no network): ticket ids, unassigned
#      and LLM-fallback listings removed. Read it and edit by hand.
pheni draft --in ~/pheni-work/summary_report.share.md --dry-run   # print the request body, send nothing
pheni draft --in ~/pheni-work/summary_report.share.md --kind letter --lang zh
#   shows the exact request body, asks y/N (skip with --yes), writes draft_letter_zh.md
```

- **发送内容：** 模型 id、`max_tokens`、公开系统提示词
  `prompts/draft/<lang>.md`，以及一条把报告作为数据放在
  `<summary_report>` … `</summary_report>` 之间的用户消息。仅此而已。
- **在任何网络调用之前拒绝（退出码 2）：** 任何规范化后形似受理编号、
  电子邮件地址、电话号码、summarize 回退标记、`<summary_report>` 分隔符
  的内容，或超过 64 KiB 的报告。错误只列出类别和行号，绝不输出匹配到的
  文本。
- **密钥：** 只来自 `ANTHROPIC_API_KEY` 环境变量（没有对应参数）。它绝不
  被打印、记录或写入文件；错误信息既不含密钥也不含请求体。把它保存在
  macOS 钥匙串里，一次只传给一条命令：
  ```sh
  security add-generic-password -a "$USER" -s pheni-anthropic -w   # prompts for the key once
  ANTHROPIC_API_KEY="$(security find-generic-password -a "$USER" -s pheni-anthropic -w)" \
    pheni draft --in ~/pheni-work/summary_report.share.md
  ```
- **模型：** `PHENI_DRAFT_MODEL`，默认 `claude-opus-5-5`。
- **输出：** `--out`，默认为 `--in` 旁边的 `draft_<kind>_<lang>.md`，权限
  0600，`O_EXCL`（绝不覆盖），位于 git 工作树内时拒绝。它是供代表修改的
  草稿；提示词禁止出现报告中没有的事实或数字。

`--kind agenda`（默认）为劳资谈判起草议程项；`--kind letter` 起草给公司
的意见书。退出码：0 成功（`--dry-run` 和回答 N 也算），1 API 失败（401/403、
429、5xx、超时/网络、拒绝各对应一条消息），2 用法或数据错误。

### `pheni ticket` —— 针对受理编号索引的状态操作

直接操作聊天服务的 `tickets.sqlite3`（只有受理编号哈希 → 状态）；对话内容
绝不会到达这里，受理编号哈希也绝不会被打印。

```sh
# DB location: --data-dir, else $PHENI_DATA_DIR, else ./data (tickets.sqlite3).
# A missing database is an error (exit 2), never created empty.
pheni ticket set ABCD-EFGH-JKMN closed     # ids normalise: case/dashes/full width OK
pheni ticket set ABCD-EFGH-JKMN 会社に提出済み   # ja/zh status labels are aliases
pheni ticket get abcd-efgh-jkmn            # prints code + ja/zh labels
pheni ticket stats                         # counts per status only
```

状态：`received`、`discussing`、`submitted_to_company`、`answered`、
`closed`。退出码：0 成功，2 用法/数据错误。

### `pheni publish` —— 每月公开进度报告

生成代表面向**全体**社员发布的 Markdown 报告（PROJECT_SPEC §7）。报告中
的一切都是公开的，因此绝不包含受理编号、受理编号哈希、摘要或比月份更精细的
日期；1–2 的计数显示为 `3件未満 / 少于3件`（0 显示为 0），这样小数字
绝不会锁定到某一位社员。受理编号索引以只读方式打开（`mode=ro`），因此发布
绝不会修改数据库。不调用 LLM。

```sh
pheni publish --month 2026-05                       # -> ./publish-2026-05.md
pheni publish --month 2026-05 --topics ./topics.yaml --commit abc1234
```

`topics.yaml` 的完整示例——两种写法都可以：带顶层 `topics:` 键的映射，或
直接的顶层列表。`status` 可以填状态码或日/中标签，报告中一律显示为对应
语言的标签，绝不显示状态码：

```yaml
topics:
  - title_ja: 画面の読み上げ
    title_zh: 屏幕朗读
    status: submitted_to_company  # -> 会社に提出済み / 已提交公司
    note_ja: 来週までに返答予定
    note_zh: 下周前答复
```

```yaml
# 直接的顶层列表也一样可用：
- title_ja: 画面の読み上げ
  title_zh: 屏幕朗读
  status: 会社に提出済み
```

报告是一个 Markdown 文件——先是由 `config/publish_template_ja.md` 构建
的日文章节，然后是由 `config/publish_template_zh.md` 构建的中文章节——
包含月份、各状态计数（标签来自 web locales）、你在 `--topics` 中手写的
专题（一个小 YAML：`{title_ja, title_zh, status, note_ja, note_zh}`；
文件格式错误时退出码 2 并指出出错的字段，绝不崩溃）、已部署的 commit
hash（仅在提供 `--commit` 时显示，否则省略），以及关于数据处理的固定
页脚。索引只按日期存储 `updated_at`，因此当某受理编号的创建月份无从
得知时，报告会说明这一点，并只显示当前总计。由于计数是截至运行当天的累计，
「当前状况」标题显示的是报告实际生成时所在的月份，而不是 `--month`。

`--out` 默认为 `publish-YYYY-MM.md`，以 0600 权限和 `O_EXCL` 写入（绝不
覆盖）。退出码：0 成功，2 用法/数据错误（`--month`/`--commit` 非法、
`--topics` 缺失或格式错误、`--out` 已存在）。

## 测试

```sh
uv run ruff check . && uv run ruff format --check .
uv run pytest tests/unit         # unit tests (LLM client uses an in-process fake server)
uv run pytest tests/privacy      # privacy constraints
PHENI_PRIVACY_STRICT=1 uv run pytest tests/privacy   # release gate: pending checks fail
```

没有测试会访问网络。反向代理的测试会运行 `PATH` 里真实的 `caddy`、`haproxy`、`pebble`、
`pebble-challtestsrv`，没有就跳过；设了 `PHENI_REQUIRE_PROXIES=1`（CI 就是这样）时，缺少任何一个都算失败。

### 待实现的隐私检查

需要后续阶段代码（受理编号索引、状态机、限流器……）的检查以
`@pytest.mark.pending(phase=..., constraint=..., reason=...)` 的形式放在
`tests/privacy/test_pending.py` 中。它们会列在每次运行末尾的
**PENDING privacy constraints** 部分。`tests/privacy/` 下的任何其他 skip
或 xfail 都会使运行失败，因此检查不会被悄悄关掉。

## CI

`.github/workflows/ci.yml` 在每个 pull request 上运行五个 job：`lint`（ruff）、
`unit`、`privacy`、`privacy-scope` 和 `e2e`（无头 Chromium）。在 `main` 的分支
保护规则中把 `privacy`（以及其他）标记为必需的状态检查。`.github/CODEOWNERS` 会把对 `tests/privacy/` 的
改动路由给代表审核。