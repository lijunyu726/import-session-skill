---
name: import-session
description: 搜索、预览并将 Codex 或 Claude Code 的历史会话导入 Antigravity 侧边栏。基于 Antigravity 官方本地 ConversationService API 创建新会话，自动清洗系统注入与工具噪音并归档完整记录。当用户说「导入 Claude/Codex 会话」「把某条历史对话接过来」「搜索 Claude/Codex 历史会话」「import session」时使用。
---

# import-session：导入 Codex / Claude Code 历史会话

脚本位于本 Skill 目录下的 `scripts/session_importer.py`（纯 Python 3 标准库，无第三方依赖）。下文中 `<SKILL_DIR>` 表示本 `SKILL.md` 所在目录。

## 能力边界

- 通过 Antigravity 官方本地 `ConversationService/CreateConversation` 接口创建新会话，不直接读写 Antigravity 底层私有 `.db`。
- 只读扫描 `~/.codex/state_5.sqlite`（及其 `rollout-*.jsonl`）和 `~/.claude/projects/**/*.jsonl`，并依据 `~/.codex/external_agent_session_imports.json` 自动去重与标注来源（`codex` / `codex+claude` / `claude`）。
- 严格剔除 `AGENTS.md` / `CLAUDE.md` 系统规则注入、`environment_context`、reasoning、tool call 及外部工具噪音标记，不改动任何源会话文件。
- 完整清洗后的对话归档到 `~/.gemini/antigravity/imported_transcripts/<source>-<short_id>.md`；超长会话默认截取开头 2 轮 + 省略说明 + 末尾最近轮次（正文上限 32,000 字符），确保不超出初始 prompt 承载。

## 标准三步流程

### 1. 搜索定位

```bash
python3 <SKILL_DIR>/scripts/session_importer.py list --query "<关键词>" --limit 20
```

可选参数：
- `--source all|codex|claude`：限定来源（默认 `all`）
- `--include-tmp`：包含 `/private/tmp` 临时测试会话

### 2. 预览清洗效果

```bash
python3 <SKILL_DIR>/scripts/session_importer.py preview <ID或前缀或路径>
```

核对标题、来源、有效消息条数、总字符数、噪音检查（系统规则残留/外部工具标记残留）以及首尾摘要。

### 3. 导入到 Antigravity

```bash
python3 <SKILL_DIR>/scripts/session_importer.py import <ID或前缀或路径> \
  --title "<可选自定义标题>" \
  --model flash
```

常用可选参数：
- `--tags "imported,from-codex"`：自定义标签（默认自动生成 `imported,from-codex`、`imported,from-codex,from-claude` 或 `imported,from-claude`）
- `--project-id <id>`：默认读取环境变量 `ANTIGRAVITY_PROJECT_ID`
- `--max-chars 32000`：调整初始 prompt 正文字符上限
- `--dry-run`：仅生成归档 Markdown 并打印请求摘要，不调用 API

## 安全与排障

- 依赖环境变量 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`（脚本不会打印 token 值）。
- 默认初始 prompt 会要求新会话中的模型仅读取并总结要点后等待用户指令，不自动执行命令或修改文件。
- 若沙箱拦截了对 `localhost` 本地接口的 HTTP 调用，请按提示在沙箱外仅重试该条命令。
