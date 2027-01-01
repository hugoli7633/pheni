# 交接手册（给下一任代表）

本手册写给接替你的「劳动者过半数代表」。你不需要懂编程也能完成日常运转；
需要改代码的部分由 agent / Claude Code 完成，你只做审核。

---

## 1. 这个系统是什么

フェニ酱是一个「意见收集助理」：社员匿名访问网页，和一个有明确任务的 AI 对话，
把意见经过追问、分类、脱敏、本人确认后，保存为一条脱敏摘要，并得到一个随机票号。
它不是通用聊天机器人：不做判断、不做承诺、不代表任何人发言；离题的使用会被礼貌拒绝。

你的日常工具是一个命令行程序 `pheni`，运行在你自己的电脑上（不在服务器上），
用来汇总、起草、更新票号状态和生成每月公开报告。

### 隐私承诺（PROJECT_SPEC 第 1 节，不可削弱）

以下约束已写成自动化测试（`tests/privacy/`），CI 中强制执行。任何 PR，包括 agent
自动生成的，都不能削弱它们：

1. **不记录身份。**不要求登录。不记录姓名和邮箱。IP 只在内存中做限流，用每日轮换
   盐值哈希后保存，不写盘、不写日志。
2. **不持久化原始对话。**对话只存在于进程内存或 tmpfs 中，会话结束或超时后立即销毁。
3. **日志中不出现对话内容。**应用日志只记录事件类型、耗时、错误码。反向代理（Caddy）
   关闭 access log，它自己的错误信息去掉客户端地址后才写进日志文件；自建入口服务器不输出日志。
4. **只保存经本人确认的脱敏摘要。**意见的摘要以明文、限制访问的文件（目录 0700、文件
   0600）暂存在服务器上，之后上传到你的 Google Drive。原始对话、未确认的草稿、未经模型
   脱敏的文字、身份信息和具体时刻都不落盘。服务器没有整盘加密，能登录服务器的管理员
   可以读到已确认的摘要，社员说明里也如实写了这一点。
5. **外部 AI 只接触脱敏汇总。**比如 Claude，且只在代表本人的离线工具链中使用，
   聊天服务本身不调用任何外部 AI。
6. **可核实。**代码、提示词、规则全部公开在 GitHub。页面上显示当前部署的 commit hash。

「对本系统的反馈」（2026-12-16 所有者决定）经本地 LLM 脱敏、社员在确认页被明确告知
会公开并确认后，作为公开 GitHub issue 发布（见 4.10 和 `docs/feedback-flow.md`）。
意见永远不会发布到 GitHub。

---

## 2. 交接清单（上任 → 你）

上任代表移交时，逐项确认：

### 2.1 已确认的意见（最重要）

意见的摘要是明文，能打开这些文件的人就能读到，所以要交接的是访问权限：

- **Google Drive**：摘要在代表个人账户的 `pheni-outbox` 文件夹里。上任按 PROJECT_SPEC 第 6 节
  在任期结束时删除自己账户里的数据；还没处理完的意见怎么交接，由两任代表当面商定。
- **rclone 授权**：Mac mini 上的 `gdrive` 远端登录的是上任的 Google 账户，要改成你自己的
  （deploy/macos/README.md「One-time rclone setup」），否则新意见仍会传到上任那里。
- **上任电脑上的副本**：`~/pheni-work` 里同步下来的意见和报告要删除。
- 能登录 Mac mini 的账户都能读到还没上传的摘要：只留必要的账户，并更换登录密码。

### 2.2 GitHub 仓库权限

仓库：`hugoli7633/pheni`。你需要被加为 collaborator（至少能审核和合并 PR，
最好有 push 权限）。CI 在 PR 上跑隐私测试和单元测试；发布门槛是
`PHENI_PRIVACY_STRICT=1 uv run pytest tests/privacy` 全绿。

交接时还要换掉反馈 issue 用的 token（4.10）：上任的 token 作废，你用自己的账号
（或仓库所有者的账号）重新创建。

### 2.3 Mac mini 和 Tailscale 账号

- **Mac mini**（家里的服务器，PROJECT_SPEC §9）：需要登录密码 / SSH 访问。
  上面跑着四个 per-user LaunchAgent：`com.pheni.llm`（本地模型 llama-server）、
  `com.pheni.app`、`com.pheni.caddy`，以及 `com.pheni.upload`（每天凌晨 4 点用 rclone 把 `outbox/*.json` 移到你的
  Google Drive `gdrive:pheni-outbox`；上传失败的文件留在 outbox 里重试，见 4.11 和
  deploy/macos/README.md「Outbox upload」）。你自己电脑上另配一个 rclone 拉取。
- **Tailscale 账号**：需要被加入 tailnet（或拿到账号），Funnel 需要在
  admin console → Settings → Funnel 中开启。公开 URL 形如
  `https://<machine>.<tailnet>.ts.net`，用 `tailscale funnel status` 查看。
- **自建入口**（启用了主网址时才有，见 4.12）：需要交接域名和 DNS 的账号、Google Cloud 项目，
  以及入口服务器在 tailnet 里的机器。证书和 ACME 账号的私钥只在 Mac mini 的
  `~/.local/share/pheni-tls`（0700），随机器一起交接，不要另外复制。

---

## 3. 日常运转（每月）

第 1–3 步（同步、汇总、起草）在**你自己的电脑**上运行（不在 Mac mini 上）。
第 4、5 步（票号、发布）直接读写聊天服务的 `tickets.sqlite3`，它只在 Mac mini
的 `$PHENI_DATA_DIR`（`~/.local/share/pheni`）下，所以要登录到 mini 上运行；
普通终端不会加载 `~/.config/pheni/pheni.env`，给这两步的命令加
`--data-dir ~/.local/share/pheni` 即可（不要把整个 env 文件 source 进终端——
那会把 GitHub token 等配置导出给之后运行的所有程序）。都在仓库目录中执行，
用 `uv run pheni ...` 或直接使用已安装的 `pheni`。

### 第 1 步：同步

服务器把已确认的意见写到 `$PHENI_DATA_DIR/outbox/*.json`，由 Mac mini 上的
`com.pheni.upload` 每天凌晨 4 点上传一次到你的 Google Drive（`gdrive:pheni-outbox`），
所以你在提交的次日看到新意见（见 4.11）。用你自己配置的 rclone 同步到本地
（`pheni` 命令不会调用 rclone）。这些文件是明文，工作目录要放在**仓库之外**，并且只有
你自己能读：

```sh
mkdir -p ~/pheni-work && chmod 700 ~/pheni-work
rclone sync gdrive:pheni-outbox ~/pheni-work/inbox
```

**用完删除 `~/pheni-work` 里的内容**（Google Drive 上的原件保留到任期结束）。

### 第 2 步：汇总（本地 LLM 聚类）

```sh
uv run pheni summarize --in ~/pheni-work/inbox --out ~/pheni-work/summary_report.md
# 中文报告：加 --lang zh
```

直接读取第 1 步同步下来的意见文件（`<随机>.json`），用**本地** LLM（与聊天服务相同的
`PHENI_LLM_BASE_URL` / `PHENI_LLM_MODEL` / `PHENI_LLM_API_KEY` 配置，绝不调用
托管 AI）把相近意见合并成主题。LLM 不可用或返回非法 JSON 时报告会降级：
该分类只列出不生成主题，标注 `(LLM unavailable: themes not generated)`。
`--out` 默认 `<in>/summary_report.md`，已存在则不覆盖；请像上面那样写到 `inbox` 之外，
因为下次 `rclone sync` 会删除 `inbox` 里 Google Drive 上没有的文件。

只要有一个文件不是完整的意见（JSON 损坏、字段缺少或未知、旧版本的 `.age` 等），命令就
列出这些文件和原因，不生成报告（退出码 2），这样不会悄悄漏掉意见。先弄清原因：重新同步，
或确认后把那个文件移到别处，再重跑。

### 第 3 步：起草（draft，Claude API）

`pheni draft` 把**脱敏汇总报告**发给 Claude（Anthropic Messages API，按量付费）起草
议题或意见书。只在你自己的电脑上运行；聊天服务里没有、也不能调用它。

**一次性准备：把 API key 放进 macOS 钥匙串**（不要写进 `.zshrc`、`.env` 或任何会被
提交、同步的文件）：

```sh
security add-generic-password -a "$USER" -s pheni-anthropic -w   # 按提示粘贴 key
```

**每月：**

```sh
# 1. 生成可外发副本（不联网）：去掉票号、未分类和 LLM 降级列表
uv run pheni draft --prepare --in ~/pheni-work/summary_report.md
#    -> ~/pheni-work/summary_report.share.md ；务必通读，必要时手改

# 2. 先看看会发什么（不联网，也不需要 key）
uv run pheni draft --in ~/pheni-work/summary_report.share.md --dry-run

# 3. 真正发送：key 只在这一条命令的环境变量里存在
ANTHROPIC_API_KEY="$(security find-generic-password -a "$USER" -s pheni-anthropic -w)" \
  uv run pheni draft --in ~/pheni-work/summary_report.share.md --kind agenda --lang ja
#    显示完整请求体并询问 y/N；同意后写出 draft_agenda_ja.md（0600，不覆盖）
#    意见书：--kind letter；中文：--lang zh；指定输出：--out FILE（不能在 git 工作区内）
```

- 发出去的只有：模型名、`max_tokens`、公开的系统提示词 `prompts/draft/<lang>.md`、
  以及夹在 `<summary_report>` … `</summary_report>` 之间的报告正文。
- 报告里只要出现像票号的字符串、邮箱、电话号码、`(LLM unavailable ...)` 标记，或超过
  64 KiB，命令就拒绝（退出码 2，**不联网**），只报告类型和行号，不回显内容。
- 模型：`PHENI_DRAFT_MODEL`，默认 `claude-opus-5-5`。
- 失败时（key 无效 401/403、限流 429、服务端 5xx、网络/超时、模型拒绝）各有一条
  提示，退出码 1；提示里不含 key，也不含报告内容。
- 生成的只是**草稿**：提示词要求不编造报告之外的事实和数字、保持概括程度，
  逐句对照汇总报告修改后再使用。用完和 `inbox`、汇总报告一起删除。

### 第 4 步：更新票号状态

```sh
# 数据库位置：--data-dir，否则 $PHENI_DATA_DIR，否则 ./data（tickets.sqlite3）。
uv run pheni ticket --data-dir ~/.local/share/pheni stats                            # 各状态的计数
uv run pheni ticket --data-dir ~/.local/share/pheni get ABCD-EFGH-JKMN               # 打印状态码 + 日/中标签
uv run pheni ticket --data-dir ~/.local/share/pheni set ABCD-EFGH-JKMN closed        # 更新状态
uv run pheni ticket --data-dir ~/.local/share/pheni set ABCD-EFGH-JKMN 会社に提出済み  # 日/中状态标签是别名
```

状态取值：`received`（受理）、`discussing`（讨论中）、`submitted_to_company`
（已提交公司）、`answered`（已有回复）、`closed`（关闭）。票号大小写、连字符、
全角均可识别。数据库缺失时报错（退出码 2），不会建空库。

### 第 5 步：发布每月公开报告

```sh
uv run pheni publish --month 2026-05 --data-dir ~/.local/share/pheni                  # -> ./publish-2026-05.md
uv run pheni publish --month 2026-05 --topics ./topics.yaml --commit abc1234 --data-dir ~/.local/share/pheni
```

生成面向全体社员的 Markdown 报告（日文段用 `config/publish_template_ja.md`，
中文段用 `config/publish_template_zh.md`）。报告全部公开，所以绝不含票号、票号哈希、
摘要正文或比月份更细的日期；1–2 件的计数显示为「3 件未満 / 少于 3 件」。
`--topics` 是你手写的 YAML，完整示例如下（两种写法都可以：带顶层 `topics:`
键的映射，或直接的顶层列表；`status` 可填状态码或日/中标签，报告中一律
显示为对应语言的标签）：

```yaml
topics:
  - title_ja: 画面の読み上げ
    title_zh: 屏幕朗读
    status: submitted_to_company  # -> 会社に提出済み / 已提交公司
    note_ja: 来週までに返答予定
    note_zh: 下周前答复
```

`--commit` 填当前部署的 commit hash，不填则省略。`--out` 默认 `publish-YYYY-MM.md`，
已存在则不覆盖。计数是截至运行当天的累计，所以「当前状况」标题显示报告实际
生成时所在的月份。生成后由你发布给社员。

---

## 4. 运维（在 Mac mini 上）

如果服务装在 Linux 服务器上，安装、更新和卸载见 `deploy/linux/README.md`，那里有一张本节命令的
对照表；其余规则（访问码、token、上传、公告）相同。

### 4.1 安装 / 卸载

先创建 env 文件（wrapper 没有它会拒绝启动；必须 `chmod 600`）。0.1.14 之前的 env 文件里
还有 `PHENI_AGE_RECIPIENTS`，新版本会忽略它，可以删掉。下面的示例与 `deploy/macos/README.md` 一致；
`PHENI_LLM_MODEL_PATH` 指向的模型文件必须存在，否则 `run-llm.sh` 拒绝启动：

```sh
mkdir -p ~/.config/pheni
cat > ~/.config/pheni/pheni.env <<'EOF'
PHENI_DATA_DIR=$HOME/.local/share/pheni
PHENI_CADDY_ROOT=<repo>/deploy/caddy
PHENI_HTTP_BIND=127.0.0.1               # loopback-only listen; Funnel is the only inbound door (funnel.md)
PHENI_LLM_BASE_URL=http://127.0.0.1:8090/v1
PHENI_LLM_MODEL=gemma-4-26b-a4b-it-qat  # also the llama-server alias (-a)
PHENI_LLM_MODEL_PATH=$HOME/pheni-models/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf
PHENI_LLM_RESPONSE_FORMAT=json_schema
PHENI_LLM_TIMEOUT_S=30
PHENI_LLM_MAX_RETRIES=2
UV_CACHE_DIR=$HOME/.local/cache/uv      # optional: keep uv's cache under ~/.local
PHENI_COMMIT_SHA=                       # = git rev-parse HEAD of the deploy
PHENI_RCLONE_REMOTE=gdrive:pheni-outbox # optional; this is the default
PHENI_GITHUB_ISSUE_TOKEN=               # feedback -> public issue; fine-grained PAT, see docs/handover.md 4.10
PHENI_EDGE_DOMAIN=                      # self-hosted entry; empty = off (deploy/edge/README.md)
PHENI_PRIMARY_URL=                      # https://... shown on the pages; both or neither,
PHENI_BACKUP_URL=                       #   and only once the self-hosted entry is in use
EOF
chmod 600 ~/.config/pheni/pheni.env
```

然后：

```sh
deploy/macos/install.sh --dry-run       # 预览，不改动 $HOME
deploy/macos/install.sh                 # 渲染 plist、建数据目录（0700）、launchctl bootstrap
                                   # 幂等，可重复运行；全程不用 sudo
```

卸载（数据目录刻意保留）：

```sh
deploy/macos/uninstall.sh               # bootout + 删除 plist；数据目录保留
```

Funnel 不受卸载影响，单独关闭：`tailscale funnel off`（语法随版本变化，
以 `tailscale funnel --help` 为准，见 `deploy/macos/funnel.md`）。

### 4.2 维护模式（Caddy 层）

维护页由 Caddy 直接提供（503，静态页面），**应用进程挂掉时也能显示**。
触发条件：flag 文件存在，或 Caddy 自己拿不到应用的响应（应用停止或重启中，
如连接被拒 → 502/504）。应用自己返回的 503（忙碌页）会原样穿过 Caddy，
不会被维护页替换。

```sh
# 进入维护模式（flag 文件内容被忽略）：
mkdir -p "${PHENI_DATA_DIR:-/srv/pheni/data}"
touch "${PHENI_DATA_DIR:-/srv/pheni/data}/maintenance.flag"

# 退出维护模式：
rm "${PHENI_DATA_DIR:-/srv/pheni/data}/maintenance.flag"
```

不需要重启 Caddy：每个请求都检查该 flag。默认文案只有「维护中，请稍后再试」（日中），
不用填写任何东西。想补充内容（例如预计恢复时间）时，把一小段 HTML 写进
`$PHENI_DATA_DIR/maintenance/maintenance_info.html`，立即生效，删掉就恢复默认；
例子见 `deploy/README.md`「Extra text on the maintenance page」。不要改仓库里的文件。
从 0.1.8 之前的版本升级、且在服务器上改过仓库文件时，先按 `deploy/README.md`
「Upgrading a running server to 0.1.8」把内容移到数据目录。

### 4.3 公告

在服务器上编辑 `$PHENI_DATA_DIR/announcements.yaml`（内容、级别 info/warning/critical、
起止时间 ISO 8601 带时区、`text_ja` / `text_zh`；格式和例子见 `config/announcements.yaml`
开头的注释）。这个文件存在时完全代替仓库里的 `config/announcements.yaml`，两者不合并；
删掉就恢复仓库默认值。文件变化后最多 10 秒自动重读，首页顶部显示横幅；列表为空或
格式错误则无横幅。

### 4.4 防护开关（control CLI）

全局开关存在 `PHENI_DATA_DIR/control.json`，应用最多每 5 秒重读一次；
文件缺失或格式错误都视为正常模式（fail safe）。用 CLI 原子修改：

```sh
uv run python -m app.guard.control --data-dir ~/.local/share/pheni show
uv run python -m app.guard.control --data-dir ~/.local/share/pheni set maintenance on
uv run python -m app.guard.control --data-dir ~/.local/share/pheni set read_only off          # 只读：只能查票号
uv run python -m app.guard.control --data-dir ~/.local/share/pheni set pause_new_sessions on  # 暂停新会话
uv run python -m app.guard.control --data-dir ~/.local/share/pheni reset                      # 全部关闭（正常模式）
```

`--data-dir` 写在子命令前面，必须是应用正在用的目录，即 `~/.config/pheni/pheni.env`
里的 `PHENI_DATA_DIR`（上面是默认安装的位置）。不写 `--data-dir`、终端里也没有
`PHENI_DATA_DIR` 时，命令拒绝执行。命令会打印实际读写的文件路径，请核对。

限流、预算等数值在 `config/limits.yaml`，每项都可用环境变量 `PHENI_LIMIT_<SECTION>_<KEY>` 覆盖。

### 4.5 查看状态

```sh
launchctl print gui/$(id -u)/com.pheni.app   | grep -E 'state|pid'
launchctl print gui/$(id -u)/com.pheni.caddy | grep -E 'state|pid'
curl -fsS http://127.0.0.1:8088/healthz     # {"status":"ok",...}
```

应用还提供 `GET /status` 页面（ok / busy / degraded / maintenance + commit hash；
degraded 表示模型不可用、暂停受理）。
页脚显示的 commit hash 必须等于部署 commit（env 文件中的 `PHENI_COMMIT_SHA`，
Caddy 进程也要设同一个值，维护页页脚才会显示）。

### 4.6 重启单个服务

```sh
launchctl kickstart -k gui/$(id -u)/com.pheni.app
launchctl kickstart -k gui/$(id -u)/com.pheni.caddy
launchctl kickstart -k gui/$(id -u)/com.pheni.llm   # 只在模型异常时才需要
```

`com.pheni.llm` 只在模型异常时才需要；加载模型期间，应用暂停受理新意见和反馈，
加载完后自动恢复（见第 6 节「本地模型挂了」）。
`com.pheni.upload` 是定时任务（每天 04:00），不是常驻服务，不在上表里——kickstart
它只会提前上传已结束日期的意见，不包括当天的（见 4.11）。四个 job 都不在时，重跑 `install.sh`（幂等）。

### 4.7 日志

`$PHENI_DATA_DIR/logs/` 下有 `app.log`、`app-error.log`、`caddy.log`、`llm.log`、
`upload.log`。日志只含
事件类型、耗时、错误码，不含对话内容和客户端 IP（隐私约束 3）。需要手工偶尔轮转。

应用的事件都写在 `app-error.log`（标准错误输出）；`app.log` 是标准输出，平时为空。
为增强匿名性，应用日志的时间只到小时，用日本时间，例如：

```
2026-12-22T14:00+09:00 INFO app.llm.client event=llm.completion_ok duration_ms=812.4
```

排障时：

- **看先后顺序**：行按发生顺序写入，同一小时内也能看出哪件事在前。
- **看耗时和错误码**：`duration_ms` 找变慢的地方，`error_code` 找失败原因。
- **确认现在的状态**：`curl -fsS http://127.0.0.1:8088/healthz`（4.5）。要看某个操作对应
  哪几行，先 `tail -f $PHENI_DATA_DIR/logs/app-error.log`，再自己操作一次。

### 4.8 访问码

社员第一次打开页面要先输入全员共享的访问码。服务器只存它的 scrypt 哈希
（`PHENI_DATA_DIR/access_code.json`，0600），不存原文；没有这个文件，生产模式
拒绝启动（开发模式 `PHENI_DEV_FAKE_STORAGE=1` 下则关闭这一层并记一条警告）。
更换完全手动，没有自动周期：

```sh
uv run python -m app.guard.access_code generate   # 随机生成一个好念的码，只在你自己的终端打印一次
# --data-dir 与 4.4 相同：应用正在用的目录；命令会打印实际写入的文件路径，请核对。
uv run python -m app.guard.access_code --data-dir ~/.local/share/pheni set   # 隐藏输入新码（两次）；也可从 stdin 读，绝不从命令行参数读
uv run python -m app.guard.access_code --data-dir ~/.local/share/pheni set --grace-hours 0   # 旧码立即失效（默认旧码再有效 24 小时）
uv run python -m app.guard.access_code --data-dir ~/.local/share/pheni show  # 只显示：文件位置、是否已设置、设置时间、旧码宽限期状态
```

提交或查询正常结束后，原会话销毁，应用签发一个全新的空会话，只带「已通过
访问码」和语言，社员接着用时不必重输。换码后（包括旧码宽限期内）不再这样续发，
已续发但还没开始使用的会话也要重新输入新码；正在进行的对话不会被打断。

应用在 5 秒内自动读到新文件，无需重启。输入时不区分大小写、全角半角，空格和
连字符可有可无。错误尝试按来源 IP 哈希计数：同一来源每分钟错 10 次就暂时
拒绝该来源（别人不受影响）；全站合计每分钟 30 次是兜底，超过时暂时拒绝所有
尝试（都在 `config/limits.yaml` 的 `access_code`）。

代表已决定：**不定期更换**，只在泄露时换；通过公司内部公告发给社员。

### 4.9 按 IP 哈希的每日会话上限

同一来源每天（日本时间 0 点换日）最多开始 20 个「反映意见 / 系统反馈」会话（查询进度不计）。
超过时显示双语的「今天已达上限，请明天再来」页面。来源 IP 只在内存里用每日
轮换的随机盐值做哈希，计数也只在内存，换盐时清零；日志里既没有 IP 也没有哈希。

**注意：公司出口 IP 共用的风险。**如果很多社员从同一个公司网络（同一个出口
IP）访问，他们共用这 20 次。社员反映「今天已达上限」时，调高上限：

```sh
# 在 ~/.config/pheni/pheni.env 里加一行（然后重启 app）：
PHENI_LIMIT_RATE_SESSIONS_PER_IP_HASH_PER_DAY=100
# 或改 config/limits.yaml 的 rate.sessions_per_ip_hash_per_day（走 PR）。0 = 关闭。
```

来源 IP 的取法：Funnel（tailscaled）把公网客户端 IP 写进 `X-Forwarded-For`，
Caddy 只信任本机回环地址并在后面追加，app 只在直接对端是回环地址时才读这个头，
取最右边一个不可信的地址。自建入口（4.12）的地址来自 HAProxy 的 PROXY 头，浏览器自带的
`X-Forwarded-For` 会被删掉。拿不到可用地址时（比如本机 curl，或 Funnel 用了
`--tcp` 模式）不做按 IP 的限制，只记事件 `guard.ip_unknown`。可信代理列表可用
`PHENI_TRUSTED_PROXIES`（逗号分隔的 IP/CIDR）修改，默认 `127.0.0.0/8,::1/128`。
细节和已验证 / 未验证的部分见 `deploy/macos/funnel.md`。

### 4.10 系统反馈 → GitHub issue（token 和标签）

经 LLM 脱敏并由社员确认的系统反馈，由应用定时作为公开 issue 发到 `hugoli7633/pheni`
（流程见 `docs/feedback-flow.md`）。部署这个功能，所有者要做三件事。没做之前什么也不会丢：
反馈留在 `$PHENI_DATA_DIR/feedback-issues/`（只有文本和语言，0600），日志里每轮有一条
`event=feedback_issue.held error_code=GITHUB_NO_TOKEN`。

**1. 创建 fine-grained personal access token**（GitHub → Settings → Developer settings →
Personal access tokens → Fine-grained tokens → *Generate new token*）：

| 项目 | 填什么 |
|---|---|
| Token name | `pheni-feedback-issues`（随意） |
| Resource owner | `hugoli7633` |
| Expiration | 建议 90 天（最长不超过 1 年）；在日历里记下到期日，到期前换新 |
| Repository access | **Only select repositories** → 只选 `hugoli7633/pheni` |
| Repository permissions | **Issues: Read and write**（Metadata: Read-only 会自动加上） |
| 其它权限 | 全部 No access（不要给 Contents、Pull requests、Actions、Administration 等） |

不要用 classic token（权限是整个账号范围的）。token 只出现一次，直接复制到下一步，
不要贴进 issue、聊天、PR 或任何文件里（除了下面的 env 文件）。

**2. 放进 Mac mini 的 env 文件并重启应用**：

```sh
# 用编辑器打开（不要用 echo，免得进 shell history）：
${EDITOR:-nano} ~/.config/pheni/pheni.env
#   加一行：
#   PHENI_GITHUB_ISSUE_TOKEN=github_pat_...
#   可选：
#   PHENI_FEEDBACK_ISSUE_DAILY_CAP=10        # 每个 JST 日最多开几个 issue，多的排到第二天
#   PHENI_FEEDBACK_ISSUE_INTERVAL_S=3600     # 每隔多久发布一次队列（秒）
#   PHENI_FEEDBACK_ISSUE_REPO=hugoli7633/pheni
chmod 600 ~/.config/pheni/pheni.env         # run-app.sh 拒绝组/其他用户可读的 env 文件
launchctl kickstart -k gui/$(id -u)/com.pheni.app
```

启动时会立刻跑一轮发布。确认：`grep feedback_issue $PHENI_DATA_DIR/logs/app-error.log | tail`
应出现 `event=feedback_issue.published`（队列为空时没有输出），而不是
`GITHUB_NO_TOKEN` / `GITHUB_BAD_TOKEN`（token 格式不对，例如多了空格或换行）/
`GITHUB_HTTP_401`（token 无效或过期）/ `GITHUB_HTTP_403` 或 `404`（权限或仓库没选对）/
`GITHUB_HTTP_422`（标签不存在等）。token 永远不会出现在日志或错误信息里。

**3. 创建标签 `member-feedback`**（只需一次；没有它 issue 会创建失败并留在队列里）：

```sh
gh label create member-feedback --repo hugoli7633/pheni \
  --color 5319e7 --description "Anonymised member feedback posted by the pheni server"
```

或在仓库网页 Issues → Labels → *New label*。

**换 token / 撤销**：在 GitHub 上 *Regenerate* 或删除旧 token，改 env 文件里的值，
`launchctl kickstart -k gui/$(id -u)/com.pheni.app`。怀疑泄露时先在 GitHub 上删掉 token
（这个 token 只能在本仓库读写 issue，泄露的后果限于此）。

**重试方式**：没有单独的 LaunchAgent。应用进程内的后台任务在启动时和之后每
`PHENI_FEEDBACK_ISSUE_INTERVAL_S` 秒发布一次队列；失败的条目留着等下一轮。
每日上限的计数在内存里，重启后当天从 0 重新计。

### 4.11 意见的每日上传

为增强匿名性，意见的文件时间统一为该条意见日期的 0 点（日本时间），并且每天只在
凌晨 4 点上传一次，只上传已经结束的日期。由此带来两点，社员说明里也写了：

- **你最多晚一天看到**：当天的意见在次日凌晨上传。
- **当天硬件故障可能丢失未上传的意见**：上传前只有 Mac mini 的硬盘上有这一份。票号可能还能
  查到「已受理」，但内容已经没有了。

遇到问题时：

- **4 点时在睡眠或关机**：唤醒后或下次登录时自动补跑。Mac 的时区必须是日本时间
  （`date +%z` 显示 `+0900`）。
- **上传失败**：每 10 分钟重试一次，最多 6 次；还不行就留在 outbox，第二天再传。
  看 `$PHENI_DATA_DIR/logs/upload.log`（只有固定的提示和 rclone 的退出码，不含文件名）和
  `launchctl print gui/$(id -u)/com.pheni.upload | grep 'last exit code'`。
- **需要立即上传**（换机器、卸载之前等）：在仓库目录运行
  `deploy/macos/run-upload.sh --now`，会把当天的也一起上传，并在终端显示 rclone 的错误原因。平时不要用，交给每日任务。
- **从旧版本升级**（不用重跑 `install.sh`）：见 deploy/macos/README.md
  「Upgrading a running Mac to the daily upload」。

### 4.12 自建入口（主网址）

可选。设了 `PHENI_EDGE_DOMAIN` 才启用；Funnel 网址一直保留，作为备用。安装、换服务器、更新、
被攻破时的切断步骤和回滚都在 `deploy/edge/README.md`，这里只列平时要知道的：

- 入口服务器只转发加密后的数据，看得到社员的 IP、时间和流量，看不到内容，也不写日志。
  Google Cloud 的 VPC 流量日志必须保持关闭。
- 主网址打不开时，先试备用网址。备用网址正常，说明问题在域名、入口服务器、tailnet 或证书；
  两个都不行，按第 6 节查 Mac mini。
- `logs/caddy.log` 里有 `self-hosted entry is OFF: ...` 时，后面就是没有启用的原因；备用网址不受影响。
- 证书由 Caddy 自动续期。每月看一次到期日（checklist §5）。DNS 的 CAA 记录写死了 ACME 账号，
  换 Mac mini 或丢了 `pheni-tls` 目录时要重新登记账号并更新记录。
- `PHENI_PRIMARY_URL` 和 `PHENI_BACKUP_URL` 决定页面是否写明两个网址和入口服务器的说明：
  启用后再设，停用时一起删掉，然后重启 app。

---

## 5. 改代码的规矩

- **所有改动走 PR + CI + 代表人工审核。**agent 不能直接部署，也不能直接合并。
- **`tests/privacy/` 是受保护区域。**确需修改时，单独开 PR 并写明理由，由代表人工
  审核。不要为了让测试通过而放宽、跳过（skip/xfail）或删除隐私测试。
- **发布门槛**：`PHENI_PRIVACY_STRICT=1 uv run pytest tests/privacy` 全绿。
  任何红意味着部署 commit 不具备发布资格。
- 常规检查：`uv run ruff check .`、`uv run pytest tests/unit`、
  `uv run pytest tests/privacy`。测试不访问网络。
- 工程约定（CLAUDE.md）：对话流转由代码状态机决定，LLM 只在状态内完成有 JSON
  schema 的子任务；用户输入一律作为数据包裹，不拼进系统指令；LLM 输出必须过
  schema 校验；配置走环境变量和 `config/`；不用 macOS 专有 API；暂停优先于宕机
  （LLM 不可用时暂停受理，票号查询照常）。

### 5.1 版本号

版本号只写在 `pyproject.toml` 的 `[project] version` 一处；应用运行时直接读取仓库里的
这个文件（读取一次后缓存，读不到时显示 `unknown`，不会崩溃），页脚显示为
`v0.1.0 (<commit 短哈希>)`。

- **内测阶段（0.x）**：每个要部署的 PR 把补丁位加一（`0.1.0` → `0.1.1` → `0.1.2` …），
  同时跑 `uv lock` 更新 `uv.lock`（CI 用 `uv sync --locked`，锁文件不一致会失败）。
  不部署的 PR（只改文档等）可以不升版本。
- **正式版**为 `1.0.0`，之后按语义化版本（不兼容改动升主版本，新功能升次版本，修复升补丁位）。
- **打 tag 和发 release**：由维护者在 PR 合并后的合并提交上打 tag `vX.Y.Z`（与
  `pyproject.toml` 的版本一致），并在 GitHub 上发 release，例如：

  ```sh
  git switch main && git pull --ff-only
  git tag -a v0.1.0 -m "v0.1.0" <合并提交>
  git push origin v0.1.0
  gh release create v0.1.0 --verify-tag --generate-notes
  ```

- agent 不打 tag、不发 release。

---

## 6. 出问题时

以下内容全部来自仓库文档（`deploy/macos/checklist.md`、`deploy/macos/funnel.md`、
`deploy/README.md`）。

### 服务挂了 / 重启后不回来

- **断电恢复（已决定：关闭 FileVault 并启用自动登录）**（checklist §1）：
  per-user LaunchAgent（`gui/$UID`）只在用户登录后启动，所以已选择关闭
  FileVault 并启用自动登录：断电后即使没人在场，机器也能自动恢复。代价是静态盘
  没有加密保护——等待上传的已确认摘要（通常不超过一天）、只含哈希的票号索引、0600 env
  文件和日志都是明文，拿到这台机器或硬盘的人可以读到（对话内容始终不落盘）。UPS 减少意外断电次数。
- 重启后先确认已自动登录、四个 LaunchAgent 都在，再检查状态（见 §4.5），然后才
  相信 Funnel URL。job 没有 pid 时用
  `launchctl kickstart -k gui/$(id -u)/<label>` 只重启那一个。
- Caddy 拿不到应用响应时（如连接被拒 → 502/504）自动接管，所有路径返回 503
  维护页——社员看到的不是裸报错。应用自己返回的 503（忙碌页）原样穿过，
  不会被替换。

### 本地模型挂了

- 熔断器：LLM 的 p95 > 30 秒、或连续 3 次失败，自动暂停受理新意见和反馈；票号查询不受
  影响，已在确认页的摘要仍可提交。对话中途失败时，刚输入的文字会在页面上还给社员。
- 恢复是自动的：冷却 60 秒后，应用每 30 秒在后台探测一次模型，不需要有人访问，也不用重启。
  日志里依次是 `guard.breaker_opened`、`guard.breaker_half_open`、`guard.breaker_closed`。
- 检查 LLM 可达：`curl -fsS "$PHENI_LLM_BASE_URL/models"`，再看首页
  有没有「暂停受理」的提示。
- `pheni summarize` 在 LLM 不可用时也会降级出报告（分类列出但不生成主题）。
- 本地模型由 `com.pheni.llm` LaunchAgent 运行 llama.cpp `llama-server`（原生跑在
  宿主机上，用 Metal GPU），退出时 launchd 会重启它（最多每 10 秒一次）；应用只靠
  `PHENI_LLM_BASE_URL` 指向它，换成任何 OpenAI 兼容运行时都不用改代码
  （见 `deploy/macos/README.md`）。开机后加载模型权重需要一段时间，
  加载完成前暂停受理。

### 其它

- 维护页的补充内容在 `$PHENI_DATA_DIR/maintenance/maintenance_info.html`（可选，见 4.2）。
- 检查 Caddy 配置：`caddy validate --config deploy/caddy/Caddyfile --adapter caddyfile`。
- 若迁到 Cloudflare 之类会解密流量的代理：「第三方看不到内容」的承诺会被削弱，
  必须如实写进 `docs/for-members.md`（见 `deploy/macos/funnel.md` 末尾）。
- 访问码：全员共享、手动更换（§4.8）；不定期更换，只在泄露时换；通过公司内部公告发放。

---

## 附：已确定事项

- `pheni draft` 的接入方式已定：API 按量付费，只在代表本人的电脑上运行
  （PROJECT_SPEC §12）。
- Mac mini 已定：M6、32 GB；本地模型用 Gemma 4 26B-A4B（Q4 量化），
  评估见 `docs/model-eval-2026-12.md`（PROJECT_SPEC §12）。
- 对话语言已定：日中双语，社员在页面上自选；`PHENI_LANG` 只决定默认显示语言（默认 `ja`）。
