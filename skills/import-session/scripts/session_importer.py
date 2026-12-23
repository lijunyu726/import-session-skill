#!/usr/bin/env python3
"""将 Codex 与 Claude Code 的历史会话搜索、预览并导入 Antigravity。

仅依赖 Python 3 标准库；通过 Antigravity 官方本地 ConversationService API 创建会话，
不直接读写 Antigravity 底层私有数据库，也不改动任何 Codex / Claude 源会话文件。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

HOME = Path.home()
CODEX_DIR = HOME / ".codex"
CODEX_DB = CODEX_DIR / "state_5.sqlite"
CODEX_IMPORTS_JSON = CODEX_DIR / "external_agent_session_imports.json"
CLAUDE_PROJECTS_DIR = HOME / ".claude" / "projects"
ARCHIVE_DIR = HOME / ".gemini" / "antigravity" / "imported_transcripts"

# Codex / Claude 中常见的系统注入标签（整块剥离）
SYSTEM_TAG_PATTERNS = [
    re.compile(r"<environment_context>.*?</environment_context>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<permissions\s+instructions>.*?</permissions\s+instructions>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<collaboration_mode>.*?</collaboration_mode>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<INSTRUCTIONS>.*?</INSTRUCTIONS>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<subagent_notification>.*?</subagent_notification>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<turn_aborted>.*?</turn_aborted>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<command-message>.*?</command-message>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<local-command-[^>]*>.*?</local-command-[^>]*>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<user_instructions>.*?</user_instructions>", re.DOTALL | re.IGNORECASE),
]

# 匹配整条应直接丢弃的纯系统注入特征
SYSTEM_BLOCK_MARKERS = (
    "# AGENTS.md instructions",
    "# CLAUDE.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<subagent_notification>",
    "<turn_aborted>",
    "<command-message>",
    "<local-command",
    "<system-reminder>",
    "You are a helpful",
)

# 匹配 Codex 导入 Claude 会话时产生的工具调用/结果文本噪音
EXTERNAL_TOOL_PREFIXES = (
    "[external_agent_tool_call:",
    "[external_agent_tool_result]",
    "[external_agent_tool_result:",
)


def fmt_mtime(ts: float | int | None) -> str:
    if not ts:
        return "-"
    try:
        val = float(ts)
        # 毫秒时间戳兼容
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def fmt_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f}KB"
    return f"{num_bytes / (1024 * 1024):.1f}MB"


def short_cwd(cwd: str) -> str:
    if not cwd:
        return "-"
    s = cwd.replace(str(HOME), "~")
    if len(s) > 28:
        return "…" + s[-27:]
    return s


def one_line(text: str, limit: int = 80) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


def load_codex_import_map() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """返回 (按 imported_thread_id 索引, 按 source_path 索引) 的导入映射。"""
    by_thread: dict[str, dict[str, Any]] = {}
    by_source: dict[str, dict[str, Any]] = {}
    if not CODEX_IMPORTS_JSON.exists():
        return by_thread, by_source
    try:
        data = json.loads(CODEX_IMPORTS_JSON.read_text(encoding="utf-8"))
        for rec in data.get("records", []):
            if not isinstance(rec, dict):
                continue
            tid = rec.get("imported_thread_id")
            sp = rec.get("source_path")
            if tid:
                by_thread[str(tid)] = rec
            if sp:
                by_source[str(sp)] = rec
    except Exception:
        pass
    return by_thread, by_source


def is_tmp_claude_path(p: Path) -> bool:
    s = str(p)
    return "/private/tmp/" in s or "-private-tmp-" in s or "/tmp/" in s


def peek_claude_meta(path: Path) -> tuple[str, str]:
    """快速读取 Claude JSONL 的 (cwd, first_user_preview)。"""
    cwd = ""
    preview = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not cwd and obj.get("cwd"):
                    cwd = str(obj["cwd"])
                if obj.get("type") == "user":
                    txt = extract_claude_user_text(obj)
                    if txt:
                        preview = one_line(txt, 80)
                        break
    except Exception:
        pass
    return cwd, preview


def collect_sessions(
    source_filter: str = "all",
    query: str = "",
    include_tmp: bool = False,
) -> list[dict[str, Any]]:
    by_thread, by_source = load_codex_import_map()
    items: list[dict[str, Any]] = []
    q = query.strip().lower()

    # 1. Codex 会话（state_5.sqlite 只读查询）
    if source_filter in ("all", "codex") and CODEX_DB.exists():
        conn = sqlite3.connect(f"file:{CODEX_DB}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                """
                SELECT id, rollout_path, updated_at, cwd, title, name,
                       first_user_message, thread_source
                FROM threads
                WHERE rollout_path IS NOT NULL
                  AND COALESCE(thread_source, '') != 'subagent'
                ORDER BY updated_at DESC
                """
            ).fetchall()
        finally:
            conn.close()

        for row in rows:
            tid, rpath, upd, cwd, title, name, fum, tsrc = row
            if not rpath:
                continue
            p = Path(rpath)
            if not p.exists():
                continue
            imp_rec = by_thread.get(str(tid))
            from_claude = imp_rec is not None
            imp_title = (imp_rec or {}).get("title") or ""
            display_title = (name or imp_title or title or fum or "").strip()
            if not display_title:
                continue
            if not include_tmp and is_tmp_claude_path(p):
                continue

            src_tag = "codex+claude" if from_claude else "codex"
            haystack = " ".join(
                str(x or "") for x in (tid, name, imp_title, title, fum, cwd, src_tag)
            ).lower()
            if q and q not in haystack:
                continue

            try:
                sz = p.stat().st_size
            except Exception:
                sz = 0
            items.append(
                {
                    "source": src_tag,
                    "format": "codex",
                    "from_claude": from_claude,
                    "id": str(tid),
                    "updated_at": float(upd or p.stat().st_mtime),
                    "cwd": str(cwd or ""),
                    "size": sz,
                    "title": one_line(display_title, 120),
                    "raw_title": display_title,
                    "path": str(p),
                    "claude_source_path": (imp_rec or {}).get("source_path") or "",
                }
            )

    # 2. Claude Code 补充会话（剔除已被 Codex 导入的 source_path）
    if source_filter in ("all", "claude") and CLAUDE_PROJECTS_DIR.exists():
        for p in CLAUDE_PROJECTS_DIR.rglob("*.jsonl"):
            if "subagents" in p.parts:
                continue
            if not include_tmp and is_tmp_claude_path(p):
                continue
            sp = str(p)
            if source_filter == "all" and sp in by_source:
                continue
            cwd, preview = peek_claude_meta(p)
            if not preview:
                continue
            sid = p.stem
            haystack = f"{sid} {cwd} {preview} {p.parent.name} claude".lower()
            if q and q not in haystack:
                continue
            try:
                st = p.stat()
                sz = st.st_size
                mtime = st.st_mtime
            except Exception:
                sz = 0
                mtime = 0.0
            items.append(
                {
                    "source": "claude",
                    "format": "claude",
                    "from_claude": True,
                    "id": sid,
                    "updated_at": mtime,
                    "cwd": cwd,
                    "size": sz,
                    "title": preview,
                    "raw_title": preview,
                    "path": sp,
                    "claude_source_path": sp,
                }
            )

    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return items


def strip_system_tags(text: str) -> str:
    cleaned = text
    for pat in SYSTEM_TAG_PATTERNS:
        cleaned = pat.sub("", cleaned)
    return cleaned.strip()


def is_pure_system_user_text(raw: str, cleaned: str) -> bool:
    if not cleaned:
        return True
    s = raw.lstrip()
    cs = cleaned.lstrip()
    # 含 AGENTS.md / CLAUDE.md / INSTRUCTIONS 系统规则注入块直接整条跳过，避免带入全局规则或凭据
    for marker in ("# AGENTS.md instructions", "# CLAUDE.md instructions", "<INSTRUCTIONS>"):
        if marker in raw:
            return True
    for marker in SYSTEM_BLOCK_MARKERS:
        if s.startswith(marker) and len(cleaned) < 20:
            return True
        if cs.startswith(marker):
            return True
    return False


def is_external_tool_noise(text: str) -> bool:
    s = text.lstrip()
    if any(s.startswith(pref) for pref in EXTERNAL_TOOL_PREFIXES):
        return True
    # 剔除整条仅由外部工具标记包裹的块
    if s.startswith("[external_agent_") and "\n" not in s:
        return True
    return False


def merge_messages(msgs: list[dict[str, str]]) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for m in msgs:
        role = m["role"]
        text = m["text"].strip()
        if not text:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["text"] += "\n\n" + text
        else:
            merged.append({"role": role, "text": text})
    return merged


def extract_claude_user_text(obj: dict[str, Any]) -> str:
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
    if not parts:
        return ""
    raw = "\n\n".join(parts)
    cleaned = strip_system_tags(raw)
    if is_pure_system_user_text(raw, cleaned):
        return ""
    return cleaned


def extract_claude_assistant_text(obj: dict[str, Any]) -> str:
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str) and not is_external_tool_noise(txt):
                    parts.append(txt)
    return "\n\n".join(p.strip() for p in parts if p.strip()).strip()


def detect_format(path: Path) -> str:
    if path.name.startswith("rollout-"):
        return "codex"
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    break
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") in ("session_meta", "response_item", "event_msg"):
                    return "codex"
                if obj.get("type") in ("user", "assistant") and "message" in obj:
                    return "claude"
    except Exception:
        pass
    return "claude"


def parse_session_file(path: Path, fmt: str | None = None) -> tuple[dict[str, Any], list[dict[str, str]]]:
    actual_fmt = fmt or detect_format(path)
    meta: dict[str, Any] = {"format": actual_fmt, "id": path.stem, "cwd": "", "timestamp": ""}
    messages: list[dict[str, str]] = []

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            if actual_fmt == "codex":
                t = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if t == "session_meta":
                    if payload.get("id"):
                        meta["id"] = str(payload["id"])
                    if payload.get("cwd"):
                        meta["cwd"] = str(payload["cwd"])
                    if payload.get("timestamp"):
                        meta["timestamp"] = str(payload["timestamp"])
                elif t == "response_item" and payload.get("type") == "message":
                    role = payload.get("role")
                    content = payload.get("content") or []
                    if role == "user":
                        parts = [
                            c.get("text", "")
                            for c in content
                            if isinstance(c, dict) and c.get("type") in ("input_text", "text")
                        ]
                        raw = "\n\n".join(p for p in parts if isinstance(p, str))
                        cleaned = strip_system_tags(raw)
                        if cleaned and not is_pure_system_user_text(raw, cleaned):
                            messages.append({"role": "user", "text": cleaned})
                    elif role == "assistant":
                        phase = payload.get("phase")
                        if phase == "commentary":
                            continue
                        if phase not in (None, "final_answer"):
                            continue
                        parts = []
                        for c in content:
                            if not isinstance(c, dict):
                                continue
                            if c.get("type") not in ("output_text", "text"):
                                continue
                            txt = c.get("text", "")
                            if not isinstance(txt, str) or not txt.strip():
                                continue
                            if is_external_tool_noise(txt):
                                continue
                            parts.append(txt.strip())
                        if parts:
                            messages.append({"role": "assistant", "text": "\n\n".join(parts)})
            else:
                if not meta["cwd"] and obj.get("cwd"):
                    meta["cwd"] = str(obj["cwd"])
                if not meta["timestamp"] and obj.get("timestamp"):
                    meta["timestamp"] = str(obj["timestamp"])
                t = obj.get("type")
                if t == "user":
                    txt = extract_claude_user_text(obj)
                    if txt:
                        messages.append({"role": "user", "text": txt})
                elif t == "assistant":
                    txt = extract_claude_assistant_text(obj)
                    if txt:
                        messages.append({"role": "assistant", "text": txt})

    merged = merge_messages(messages)
    return meta, merged


def resolve_target(id_or_path: str) -> dict[str, Any]:
    candidate = Path(id_or_path).expanduser()
    if candidate.exists() and candidate.is_file():
        fmt = detect_format(candidate)
        meta, _ = parse_session_file(candidate, fmt)
        by_thread, by_source = load_codex_import_map()
        imp_rec = by_thread.get(meta["id"]) or by_source.get(str(candidate))
        from_claude = (fmt == "claude") or (imp_rec is not None)
        src_tag = "claude" if fmt == "claude" else ("codex+claude" if from_claude else "codex")
        return {
            "source": src_tag,
            "format": fmt,
            "from_claude": from_claude,
            "id": meta["id"],
            "cwd": meta["cwd"],
            "title": (imp_rec or {}).get("title") or candidate.stem,
            "raw_title": (imp_rec or {}).get("title") or candidate.stem,
            "path": str(candidate.resolve()),
        }

    # 按 ID 精确或前缀匹配
    all_items = collect_sessions(source_filter="all", query="", include_tmp=True)
    exact = [x for x in all_items if x["id"] == id_or_path]
    if len(exact) == 1:
        return exact[0]
    prefix = [x for x in all_items if x["id"].startswith(id_or_path) or x["id"].endswith(id_or_path)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise SystemExit(
            f"ID 前缀 {id_or_path!r} 匹配到多条会话，请提供更长的 ID：\n"
            + "\n".join(f"  - {x['source']} {x['id']} | {x['title']}" for x in prefix[:10])
        )
    raise SystemExit(f"未找到匹配的会话或文件：{id_or_path}")


def format_source_label(item: dict[str, Any]) -> str:
    if item["source"] == "codex+claude":
        return "Codex（原 Claude Code 导入）"
    if item["source"] == "codex":
        return "Codex"
    return "Claude Code"


def format_messages_md(msgs: list[dict[str, str]]) -> str:
    blocks = []
    for i, m in enumerate(msgs, 1):
        label = "用户" if m["role"] == "user" else "助手"
        blocks.append(f"### [{i}] {label}\n\n{m['text']}")
    return "\n\n---\n\n".join(blocks)


def write_archive_markdown(
    item: dict[str, Any],
    meta: dict[str, Any],
    msgs: list[dict[str, str]],
    title: str,
) -> Path:
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    safe_src = item["source"].replace("+", "-")
    short_id = re.sub(r"[^a-zA-Z0-9_-]", "", item["id"])[:12] or "session"
    out_path = ARCHIVE_DIR / f"{safe_src}-{short_id}.md"

    header = [
        f"# {title}",
        "",
        f"- 来源：{format_source_label(item)}",
        f"- 会话 ID：`{item['id']}`",
        f"- 原始工作目录：`{meta.get('cwd') or item.get('cwd') or '-'}`",
        f"- 原始会话文件：`{item['path']}`",
        f"- 归档时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 有效消息条数：{len(msgs)}",
        "",
        "---",
        "",
        format_messages_md(msgs),
        "",
    ]
    out_path.write_text("\n".join(header), encoding="utf-8")
    return out_path


def build_import_prompt(
    item: dict[str, Any],
    meta: dict[str, Any],
    msgs: list[dict[str, str]],
    title: str,
    archive_path: Path,
    max_chars: int,
) -> tuple[str, int]:
    total = len(msgs)
    rendered = [
        f"### [{i}] {'用户' if m['role'] == 'user' else '助手'}\n\n{m['text']}"
        for i, m in enumerate(msgs, 1)
    ]
    full_body = "\n\n---\n\n".join(rendered)

    if len(full_body) <= max_chars or total <= 4:
        body = full_body
        included = total
    else:
        head_blocks = rendered[:2]
        head_len = sum(len(b) for b in head_blocks) + 12
        tail_budget = max(max_chars - head_len - 300, 4000)

        tail_blocks: list[str] = []
        used = 0
        for block in reversed(rendered[2:]):
            cost = len(block) + 7
            if used + cost > tail_budget and tail_blocks:
                break
            tail_blocks.append(block)
            used += cost
        tail_blocks.reverse()

        omitted = total - len(head_blocks) - len(tail_blocks)
        if omitted <= 0:
            body = full_body
            included = total
        else:
            omit_note = (
                f"> *[中间已省略 {omitted} 条历史消息；完整清洗后的对话记录已归档至 "
                f"`{archive_path}`，如需细节可按需读取该文件]*"
            )
            body = (
                "\n\n---\n\n".join(head_blocks)
                + "\n\n---\n\n"
                + omit_note
                + "\n\n---\n\n"
                + "\n\n---\n\n".join(tail_blocks)
            )
            included = len(head_blocks) + len(tail_blocks)

    cwd = meta.get("cwd") or item.get("cwd") or "-"
    prompt = (
        "[历史会话导入上下文]\n"
        f"- 原始标题：{title}\n"
        f"- 来源：{format_source_label(item)}\n"
        f"- 原始工作目录：{cwd}\n"
        f"- 原始会话文件：{item['path']}\n"
        f"- 清洗后完整记录：{archive_path}\n"
        f"- 有效对话轮数：{total} 条（本次载入 {included} 条）\n\n"
        "> 请仅读取并掌握以下历史会话上下文，用 3～5 条简洁要点总结："
        "1）背景与目标；2）已完成的关键成果与文件路径；3）当前停在哪一步及待继续事项。"
        "总结后立即停止并等待我的下一步指令，**不要执行任何命令，也不要修改任何文件**。\n\n"
        "---\n\n"
        + body
    )
    return prompt, included


def call_create_conversation(
    title: str,
    model: str,
    tags: list[str],
    prompt_text: str,
    project_id: str | None,
) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        raise SystemExit(
            "缺少环境变量 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN，"
            "请在 Antigravity 会话终端内执行。"
        )

    payload: dict[str, Any] = {
        "title": title,
        "model": model,
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    if project_id:
        payload["projectId"] = project_id

    url = f"http://{addr}/product.v1.ConversationService/CreateConversation"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise SystemExit(f"CreateConversation HTTP {e.code}: {err_body}")
    except Exception as e:
        raise SystemExit(f"CreateConversation 请求失败: {e}")


def cmd_list(args: argparse.Namespace) -> None:
    items = collect_sessions(
        source_filter=args.source,
        query=args.query,
        include_tmp=args.include_tmp,
    )
    shown = items[: args.limit]
    print(f"匹配 {len(items)} 条会话（展示前 {len(shown)} 条）：\n")
    print(f"{'SOURCE':<12} {'ID':<12} {'UPDATED':<16} {'SIZE':>7}  {'CWD':<28} TITLE")
    print("-" * 110)
    for it in shown:
        sid = it["id"][:12]
        print(
            f"{it['source']:<12} {sid:<12} {fmt_mtime(it['updated_at']):<16} "
            f"{fmt_size(it['size']):>7}  {short_cwd(it['cwd']):<28} {it['title']}"
        )


def cmd_preview(args: argparse.Namespace) -> None:
    item = resolve_target(args.target)
    meta, msgs = parse_session_file(Path(item["path"]), item["format"])
    total_chars = sum(len(m["text"]) for m in msgs)
    print(f"标题：{item['raw_title']}")
    print(f"来源：{format_source_label(item)}")
    print(f"ID：{item['id']}")
    print(f"工作目录：{meta.get('cwd') or item.get('cwd') or '-'}")
    print(f"文件：{item['path']}")
    print(f"有效消息条数：{len(msgs)}（清洗后总字符：{total_chars}）")

    if not msgs:
        print("\n[警告] 清洗后有效消息为 0 条。")
        return

    # 安全检查：确认没有 AGENTS.md / CLAUDE.md 系统注入残留
    has_sys_leak = any("# AGENTS.md instructions" in m["text"] or "# CLAUDE.md instructions" in m["text"] for m in msgs)
    has_tool_leak = any(is_external_tool_noise(m["text"]) for m in msgs)
    print(f"噪音检查：系统规则残留={'有!' if has_sys_leak else '无'}，外部工具标记残留={'有!' if has_tool_leak else '无'}")

    print("\n--- 前 2 条 ---")
    for i, m in enumerate(msgs[:2], 1):
        role = "用户" if m["role"] == "user" else "助手"
        print(f"[{i}] {role}: {one_line(m['text'], 120)}")

    if len(msgs) > 2:
        print("\n--- 最后 2 条 ---")
        start_idx = max(len(msgs) - 2, 2)
        for i, m in enumerate(msgs[start_idx:], start_idx + 1):
            role = "用户" if m["role"] == "user" else "助手"
            print(f"[{i}] {role}: {one_line(m['text'], 120)}")


def default_tags_for(item: dict[str, Any]) -> list[str]:
    if item["source"] == "codex+claude":
        return ["imported", "from-codex", "from-claude"]
    if item["source"] == "codex":
        return ["imported", "from-codex"]
    return ["imported", "from-claude"]


def cmd_import(args: argparse.Namespace) -> None:
    item = resolve_target(args.target)
    meta, msgs = parse_session_file(Path(item["path"]), item["format"])
    if not msgs:
        raise SystemExit(f"会话清洗后无有效消息，终止导入：{item['path']}")

    title = (args.title or item["raw_title"] or item["id"][:12]).strip()
    tags = (
        [t.strip() for t in args.tags.split(",") if t.strip()]
        if args.tags
        else default_tags_for(item)
    )
    project_id = (
        args.project_id
        if args.project_id is not None
        else os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    ) or None

    archive_path = write_archive_markdown(item, meta, msgs, title)
    prompt_text, included = build_import_prompt(
        item=item,
        meta=meta,
        msgs=msgs,
        title=title,
        archive_path=archive_path,
        max_chars=args.max_chars,
    )

    if args.dry_run:
        print("[DRY-RUN] 未调用 CreateConversation API")
        print(f"  title: {title}")
        print(f"  model: {args.model}")
        print(f"  projectId: {project_id}")
        print(f"  tags: {tags}")
        print(f"  messages: {len(msgs)} total / {included} included")
        print(f"  prompt chars: {len(prompt_text)}")
        print(f"  archive: {archive_path}")
        return

    resp = call_create_conversation(
        title=title,
        model=args.model,
        tags=tags,
        prompt_text=prompt_text,
        project_id=project_id,
    )
    conv = resp.get("conversation", {})
    cid = conv.get("id", "")
    ann = conv.get("annotations", {}) or {}
    md = conv.get("metadata", {}) or {}
    state = conv.get("state", {}) or {}
    print("导入成功：")
    print(f"  conversationId: {cid}")
    print(f"  title: {ann.get('title') or title}")
    print(f"  tags: {md.get('tags') or tags}")
    print(f"  runState: {state.get('runState', '-')}")
    print(f"  messages: {len(msgs)} total / {included} included")
    print(f"  prompt chars: {len(prompt_text)}")
    print(f"  archive: {archive_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Codex / Claude Code 会话导入 Antigravity 工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出或搜索去重后的历史会话")
    p_list.add_argument("--query", "-q", default="", help="按标题/目录/ID 关键字筛选")
    p_list.add_argument("--source", choices=["all", "codex", "claude"], default="all")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--include-tmp", action="store_true", help="包含 /private/tmp 临时会话")
    p_list.set_defaults(func=cmd_list)

    p_prev = sub.add_parser("preview", help="只读预览单条会话的清洗结果")
    p_prev.add_argument("target", help="会话 ID（支持前缀）或 JSONL 文件路径")
    p_prev.set_defaults(func=cmd_preview)

    p_imp = sub.add_parser("import", help="将单条会话导入 Antigravity")
    p_imp.add_argument("target", help="会话 ID（支持前缀）或 JSONL 文件路径")
    p_imp.add_argument("--title", default="", help="自定义导入后的会话标题")
    p_imp.add_argument("--model", default="flash", help="新建会话使用的模型（默认 flash）")
    p_imp.add_argument("--tags", default="", help="逗号分隔的标签，默认自动生成")
    p_imp.add_argument("--project-id", default=None, help="目标 projectId，默认取 ANTIGRAVITY_PROJECT_ID")
    p_imp.add_argument("--max-chars", type=int, default=32000, help="注入初始 prompt 的正文字符上限")
    p_imp.add_argument("--dry-run", action="store_true", help="仅生成归档文件并打印请求摘要")
    p_imp.set_defaults(func=cmd_import)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
