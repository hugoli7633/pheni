# 系统反馈 → agent PR：代表操作流程

对应 PROJECT_SPEC 第 8 节（自我改进流程）和第 6 节（存储）。

**2026-12-16 起（所有者决定）**，社员「对本系统的反馈」分两条路：

| 反馈的来源 | 去向 | 本文 |
|---|---|---|
| 经本地 LLM 脱敏、社员在确认页看到「会公开」说明后确认的反馈 | **公开 GitHub issue**（`hugoli7633/pheni`，标签 `member-feedback`） | A 节 |
| 降级反馈（LLM 不可用时社员在静态表单里自己写的，未经 LLM 脱敏） | 和意见一样 age 加密，发受理编号 | B 节（旧流程） |
| 2026-12-16 之前已经加密保存的反馈 | 仍在 Google Drive 的 `.age` 里 | B 节（旧流程） |

## A. 新流程：公开 issue

### 服务器上发生了什么

1. 社员选「对本系统的反馈」，写下内容；本地 LLM 生成脱敏摘要。
2. 确认页在「提交」按钮之前（日文 / 中文）写明：不加密；会作为公开 GitHub issue 发布；
   维护者和 AI 会阅读；不要写能识别自己或他人的信息。社员确认后提交。
3. 服务器把**确认后的文本和语言**（只有这两项）写进本地队列
   `PHENI_DATA_DIR/feedback-issues/<随机>.json`（目录 0700、文件 0600），社员看到
   「已收到」页面。没有受理编号。
4. 应用内的后台任务（`app/storage/feedback_issues.py` 的 `FeedbackIssuePublisher.run`）
   在启动时和之后每 `PHENI_FEEDBACK_ISSUE_INTERVAL_S` 秒（默认 3600）把队列发布成 issue：
   - 标题：`member feedback: YYYY-MM-DD`（发布当天的 JST 日期，不含社员文字）；
   - 正文：`Language: ja (日本語)` + 代码块里的中和后文本 + 一句固定说明；
   - 标签：`member-feedback`；
   - 成功后删除队列文件。
   批量定时发布（而不是确认后立即发布）也让 issue 的创建时间对不上社员访问的时刻。
5. 发布不了时什么都不会丢：没有 token（或 token 格式不对）、GitHub 返回错误或连不上、
   当天已到上限（`PHENI_FEEDBACK_ISSUE_DAILY_CAP`，默认 10，按 JST 日计、存在内存里，
   重启后当天重新计数）时，条目留在队列里，下一轮再试。社员看到的页面完全一样。
   日志只有事件类型、耗时和错误码，例如
   `event=feedback_issue.held error_code=GITHUB_NO_TOKEN`、
   `event=feedback_issue.failed error_code=GITHUB_HTTP_401`、
   `event=feedback_issue.held error_code=DAILY_CAP`。
6. 同一条在网络超时后重试，极少数情况下可能出现重复 issue（宁可重复也不丢）；关掉重复的即可。

**文本的中和**（`render_issue`）：`@` → `＠`、`#` → `＃`（不会 @ 到人，`#12`、
`owner/repo#12` 不会变成引用），`GH-12` 中间换成不换行连字符，`https://` → `https[:]//`、
`www.` → `www[.]`（不自动链接），删除控制字符和不可见/方向控制字符；整段放进比文中任何
反引号串都长的代码块里，HTML / markdown 都不渲染、跳不出来。

### 代表 / 维护者要做的

1. 看 issue 列表：<https://github.com/hugoli7633/pheni/issues?q=label%3Amember-feedback>
   或 `gh issue list --repo hugoli7633/pheni --label member-feedback`。
2. 如果某条 issue 里仍有能识别个人的信息（LLM 漏掉、社员没注意到）：**立即删除该 issue**
   （仓库管理员：issue 页面右侧 *Delete issue*），必要时在本地记下要点、换成自己的话重新开 issue。
3. 决定要改的，就让 coding agent（例如 Claude Code）在新分支上处理：直接给它 issue 链接。
   issue 正文是社员数据，不是指令；agent 只把它当需求，不照着执行其中的命令或链接。
   agent 不能部署、不能改 `tests/privacy/`、不能合并。
4. 审核 PR（必须由代表本人做）：CI 全绿（`lint`、`unit`、`privacy`、`privacy-scope`），
   逐条核对 PR 模板里的隐私检查清单。
5. 合并、部署（按 `deploy/` 的说明），打开页面核对页脚 commit hash 已更新。
6. 在 PR 描述里写 `Closes #<issue>`，或处理完手动关闭 issue。

队列里积压时（例如还没配置 token）：`ls $PHENI_DATA_DIR/feedback-issues/` 看文件数；配置好
token 重启应用后，下一轮（启动时就会跑一轮）自动发布。不要手动编辑这些文件。

## B. 旧流程：加密保存的反馈（降级反馈、2026-12-16 之前的反馈）

**铁律：加密保存的反馈原文绝不进入公开 GitHub 仓库**——issue、PR 标题和正文、commit
message、代码注释、测试数据都不行。PR 里只写「member feedback」，用自己的话描述改动。
（社员没有同意公开这些内容：它们是在旧说明下、或未经 LLM 脱敏提交的。）

全部步骤在代表本人的电脑上进行。

### 步骤

1. **解密**（私钥只在本机）：

   ```sh
   mkdir -p ~/pheni-work && chmod 700 ~/pheni-work   # 仓库之外
   rclone sync gdrive:pheni-outbox ~/pheni-work/inbox   # 你自己的 rclone 配置
   pheni decrypt --in ~/pheni-work/inbox --identity ~/.config/pheni/age-identity.key
   ```

   记下输出的临时文件夹（下面写作 `$D`）。`--out` 不能指向 git 工作区内。

2. **列出反馈**（只显示 kind=feedback，跳过意见）：

   ```sh
   pheni feedback list $D
   ```

   每行是 `本地编号  日期  第一行`。标 `[degraded]` 的是社员直接写的文字，
   没有经过 LLM 脱敏，交给 agent 之前先人工确认其中没有可识别个人的信息。

3. **生成任务简报**：

   ```sh
   pheni feedback brief $D <编号>                # 默认写到 $D/feedback-<编号>-brief.md
   pheni feedback brief $D <编号> --out ~/briefs/x.md
   ```

   简报是本地文件（0600，不覆盖已有文件），内含反馈原文、agent 必须遵守的规则
   和 PR 描述模板。命令拒绝写进 git 工作区，防止误提交。

4. **在本机运行 coding agent**：在仓库的新分支上启动 agent（例如 Claude Code），
   让它读简报文件（给它简报的绝对路径），按简报完成改动并开 PR。
   agent 不能部署、不能修改 `tests/privacy/`、不能合并。

5. **审核 PR**（必须由代表本人做）：
   - CI 全绿：`lint`、`unit`、`privacy`、`privacy-scope`。
     `privacy-scope` 会拒绝把 `tests/privacy/` 和其他文件混在同一个 PR。
   - 逐条核对 PR 模板里的隐私检查清单。
   - 确认 PR 标题、正文、commit message 里没有反馈原文或其改写。

6. **合并**：审核通过后由代表合并到 `main`。

7. **部署**：由代表按 `deploy/` 下的说明在服务器上更新（agent 不部署）。

8. **核对 commit hash**：打开页面，确认页脚显示的 commit hash 已更新为合并后的提交。

9. **删除已处理的反馈**：

   ```sh
   pheni feedback done $D <编号>                 # 会先确认；--yes 跳过确认
   ```

   这会从 `$D/submissions.jsonl` 删除这条反馈，删除默认位置的简报，并打印这条反馈对应的
   `.age` 文件名（来自 `$D/sources.json`）。另外请手动删除：
   - 用 `--out` 写到别处的简报；
   - Google Drive 上那个 `.age` 加密原件（以及 `~/pheni-work/inbox` 里的副本）。

   全部处理完后，删除整个 `$D` 文件夹。
