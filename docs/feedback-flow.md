# 系统反馈 → agent PR：代表操作流程

对应 PROJECT_SPEC 第 8 节（自我改进流程）和第 6 节（存储）。

社员「对本系统的反馈」经本地 LLM 脱敏、由社员在看到「会公开」的说明后确认，作为
**公开 GitHub issue** 发布（`hugoli7633/pheni`，标签 `member-feedback`；2026-12-16 所有者决定）。
没有别的去向：LLM 不可用时暂停受理反馈，未经脱敏的文字不会保存，也不会发布（0.1.14 起）。

## 服务器上发生了什么

1. 社员选「对本系统的反馈」，写下内容；本地 LLM 生成脱敏摘要。
2. 确认页在「提交」按钮之前（日文 / 中文）写明：会作为公开 GitHub issue 发布；维护者和 AI 会阅读；不要写能识别自己或他人的信息。社员确认后提交。
3. 服务器把**确认后的文本和语言**（只有这两项）写进本地队列
   `PHENI_DATA_DIR/feedback-issues/<随机>.json`（明文；目录 0700、文件 0600，
   文件时间只到日期），社员看到「已收到」页面。没有受理编号。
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

## 代表 / 维护者要做的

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
