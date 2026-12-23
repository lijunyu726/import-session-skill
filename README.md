# import-session-skill

将 **Codex** 与 **Claude Code** 的本地历史会话搜索、预览并导入 **Antigravity** 侧边栏的 Agent Skill。

## 用途与能力边界

- **数据源**：只读扫描本机 `~/.codex/state_5.sqlite`（及其 `rollout-*.jsonl`）和 `~/.claude/projects/**/*.jsonl`，并依据 `~/.codex/external_agent_session_imports.json` 自动去重与标记来源（`codex` / `codex+claude` / `claude`）。
- **导入机制**：通过 Antigravity 官方本地 `ConversationService/CreateConversation` 接口创建新会话，把清洗后的历史对话作为上下文交接给新会话（不触碰 Antigravity 底层私有 `.db` 或 `.pb` 文件，也不改动任何源会话文件）。
- **清洗与归档**：
  - 自动剔除 `AGENTS.md` / `CLAUDE.md` 系统规则注入、`<environment_context>`、reasoning、`commentary` 以及 `[external_agent_tool_call:` / `[external_agent_tool_result]` 等工具噪音；
  - 将完整清洗后的对话归档至 `~/.gemini/antigravity/imported_transcripts/<source>-<short_id>.md`；
  - 超长会话自动保留开头 2 轮 + 省略说明（含完整归档路径）+ 末尾最近轮次（默认正文上限 32,000 字符）。
- **局限**：导入结果是带接手上下文和要点确认的新会话，而非还原成多轮独立气泡。

## 技术栈

- Python 3（仅标准库，无第三方依赖）
- Antigravity 本地 HTTP+JSON API（`product.v1.ConversationService`）

## 安装

使用 npm 的 `skills` 工具安装（不指定 `-a`，由你在交互界面自行选择安装到哪些工具，如 Antigravity、Claude Code、Codex 等）：

```bash
npx skills add lijunyu726/import-session-skill
```

如需全局安装（同样交互选择目标工具）：

```bash
npx skills add lijunyu726/import-session-skill -g
```

> 说明：若仓库为私有，执行 `npx skills add` 需本机已登录对应的 Git / GitHub 凭证；如公开仓库则可直接免登录安装。

## 运行与使用

安装后，在 Antigravity 对话中直接说「导入 Claude/Codex 会话」「把某条历史对话接过来」「搜索 Claude/Codex 历史会话」即可触发；也可直接运行脚本（以下以 skill 安装目录为 `<SKILL_DIR>`）：

```bash
# 1. 列出 / 搜索去重后的历史会话
python3 <SKILL_DIR>/scripts/session_importer.py list --query "<关键词>" --limit 20

# 2. 只读预览清洗效果与噪音检查
python3 <SKILL_DIR>/scripts/session_importer.py preview <ID或前缀或文件路径>

# 3. 导入到 Antigravity（需在 Antigravity 会话终端内运行，依赖 ANTIGRAVITY_LS_ADDRESS 和 ANTIGRAVITY_CSRF_TOKEN）
python3 <SKILL_DIR>/scripts/session_importer.py import <ID或前缀或文件路径> \
  --title "<可选自定义标题>" \
  --model flash
```

常用参数：
- `list`：`--source all|codex|claude`、`--query`、`--limit`、`--include-tmp`
- `import`：`--title`、`--model`（默认 `flash`）、`--tags`、`--project-id`（默认取 `ANTIGRAVITY_PROJECT_ID`）、`--max-chars`（默认 `32000`）、`--dry-run`

## 验证方式

```bash
python3 skills/import-session/scripts/session_importer.py list --limit 5
python3 skills/import-session/scripts/session_importer.py preview <会话ID>
python3 skills/import-session/scripts/session_importer.py import <会话ID> --dry-run
```
