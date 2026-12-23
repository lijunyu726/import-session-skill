# AGENTS.md

## 项目定位

本仓库维护单个 Agent Skill `import-session`，用于将本机 Codex 与 Claude Code 的历史会话清洗后，通过 Antigravity 官方 `ConversationService/CreateConversation` 接口导入 Antigravity。

## 目录规范

- `skills/import-session/SKILL.md`：Skill 元数据（YAML frontmatter 的 `name` 必须与目录名 `import-session` 一致）与使用规范。
- `skills/import-session/scripts/session_importer.py`：纯 Python 3 标准库脚本，禁止引入第三方依赖。

## 关键设计与安全边界

1. **绝不直接修改 Antigravity 底层数据库**：严禁写入 `~/.gemini/antigravity/conversations/*.db`、`conversation_summaries.db` 或 `agyhub_summaries_proto.pb`；只通过官方 `ConversationService` HTTP 接口创建会话。
2. **绝不修改源会话文件**：对 `~/.codex/` 与 `~/.claude/` 仅做只读访问（SQLite 必须用 `mode=ro` 只读 URI 打开）。
3. **严格过滤系统规则与凭据注入**：Codex `rollout-*.jsonl` 中的 `role="user"` 消息常混入 `AGENTS.md` / `CLAUDE.md` 系统规则注入（可能含个人凭据），清洗逻辑必须整块剔除，禁止写入归档 Markdown 或导入 prompt。
4. **不输出敏感环境变量**：脚本读取 `ANTIGRAVITY_CSRF_TOKEN` 后仅用于请求头，禁止打印到标准输出、错误日志或归档文件。
5. **去重策略**：同时扫描 Codex 与 Claude Code 时，以 `~/.codex/external_agent_session_imports.json` 中的 `source_path` 为准跳过已导入 Codex 的 Claude 会话，避免重复列出。

## 验证方式

修改脚本或 `SKILL.md` 后至少验证：

1. `python3 -m py_compile skills/import-session/scripts/session_importer.py`
2. `python3 skills/import-session/scripts/session_importer.py list --limit 5`
3. 抽选至少一条 Codex 原生会话和一条 Claude/Codex 导入会话运行 `preview`，确认「系统规则残留=无，外部工具标记残留=无」。
4. 使用 `--dry-run` 验证归档文件生成与请求摘要无异常。

## 回退方法

- 代码改动：`git revert <commit>` 或 `git checkout -- <file>`。
- 已导入的 Antigravity 测试会话：可在 Antigravity 侧边栏删除，或通过 `ConversationService/DeleteConversation` / `UpdateConversation(archived=true)` 清理。
