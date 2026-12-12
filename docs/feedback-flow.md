# 系统反馈 → agent PR：代表操作流程

对应 PROJECT_SPEC 第 8 节（自我改进流程）和第 6 节（系统反馈处理后删除）。
全部步骤在代表本人的电脑上进行。

**铁律：反馈原文绝不进入公开 GitHub 仓库**——issue、PR 标题和正文、commit
message、代码注释、测试数据都不行。PR 里只写「member feedback」，用自己的话描述改动。

## 步骤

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
