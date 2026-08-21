#!/usr/bin/env python3
"""Claude Code session adapter for Rotom.

Claude Code persists full session transcripts as JSONL under

  ~/.claude/projects/<project-slug>/<session-uuid>.jsonl

Unlike Hermes/OpenClaw, no capture plugin is needed: the transcript already
contains everything Rotom's lanes want —

  - "user" records        prompt text, or tool_result batches
  - "assistant" records   one per streamed chunk; chunks share message.id, so
                          merging by id yields exactly one message per API
                          call, with REAL provider usage (input, cache read,
                          cache write, output) on each
  - "attachment" records  hook outputs. SessionStart hooks carry the Honcho
                          session-start injection (directives + summary +
                          peer card); UserPromptSubmit hooks carry the
                          per-turn injected context. These power the Honcho
                          lane — Claude Code's analogue of Hermes'
                          <memory-context> block.

The compiled system prompt itself is NOT persisted by Claude Code, so the
system layer is a stub plus the captured SessionStart injection.

Records with isSidechain=true (subagent transcripts) are skipped.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

SID_PREFIX = "cc:"
ID = "claude-code"
LABEL = "Claude Code"
COLOR = "#d97757"
PREFIX = SID_PREFIX

PROMPT_MARKERS = [
    ("Capture note", "[Claude Code compiled system prompt is not persisted"),
    ("Honcho session start", "[Honcho Memory"),
    ("Hook context", "SessionStart hook"),
]

CLAUDE_HOME = Path(os.environ.get("CLAUDE_HOME", Path.home() / ".claude"))
PROJECTS_DIR = Path(os.environ.get("ROTOM_CLAUDE_PROJECTS", CLAUDE_HOME / "projects"))

# list_sessions cache: path -> (mtime, size, summary dict)
_SCAN_CACHE: dict = {}

_RE_MODEL = re.compile(r'"model"\s*:\s*"([^"]+)"')
_RE_MSGID = re.compile(r'"id"\s*:\s*"(msg_[^"]+)"')
_RE_TS = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
_RE_USAGE_NUM = {
    "input": re.compile(r'"input_tokens"\s*:\s*(\d+)'),
    "output": re.compile(r'"output_tokens"\s*:\s*(\d+)'),
    "cache_read": re.compile(r'"cache_read_input_tokens"\s*:\s*(\d+)'),
    "cache_write": re.compile(r'"cache_creation_input_tokens"\s*:\s*(\d+)'),
}


def _parse_ts(ts):
    if not ts:
        return None
    if isinstance(ts, (int, float)):
        return float(ts) / 1000.0 if ts > 1e12 else float(ts)
    try:
        s = str(ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _bare_id(session_id: str) -> str:
    return session_id[len(SID_PREFIX):] if session_id.startswith(SID_PREFIX) else session_id


def _sid(bare: str) -> str:
    return f"{SID_PREFIX}{bare}"


def _project_label(slug: str) -> str:
    """-Users-courtlandleer-honcho-pricing -> ~/honcho-pricing (best effort)."""
    home = str(Path.home()).replace("/", "-")
    if slug.startswith(home):
        rest = slug[len(home):].lstrip("-")
        return "~/" + rest.replace("-", "/") if rest else "~"
    return slug


def _iter_session_files():
    if not PROJECTS_DIR.exists():
        return
    for proj in sorted(PROJECTS_DIR.iterdir()):
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):
            yield proj.name, f


def _flatten_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                if p.get("type") == "text" and p.get("text"):
                    parts.append(str(p["text"]))
                elif p.get("type") == "tool_result":
                    inner = p.get("content")
                    t = _flatten_text(inner)
                    if t:
                        parts.append(t)
        return "\n".join(x for x in parts if x)
    return str(content)


def _hook_context_strings(att: dict) -> list[str]:
    """Pull injected-context strings out of a hook attachment record."""
    out = []
    content = att.get("content")
    if isinstance(content, list):
        out.extend(str(c) for c in content if c)
    elif isinstance(content, str) and content.strip():
        out.append(content)
    stdout = att.get("stdout")
    if isinstance(stdout, str) and stdout.strip():
        try:
            parsed = json.loads(stdout)
            extra = ((parsed.get("hookSpecificOutput") or {}).get("additionalContext"))
            if extra:
                out.append(str(extra))
        except Exception:
            out.append(stdout)
    return [s for s in out if s and s.strip()]


# ---------------------------------------------------------------------------
# Cheap per-file summary for the sessions list (no full JSON parse)
# ---------------------------------------------------------------------------

def _scan_file(path: Path) -> dict | None:
    try:
        st = path.stat()
    except OSError:
        return None
    cached = _SCAN_CACHE.get(str(path))
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]

    title = None
    first_user_text = None
    model = None
    started_at = None
    user_count = 0
    call_ids: dict[str, dict] = {}
    try:
        with path.open() as fh:
            for line in fh:
                if '"isSidechain":true' in line or '"isSidechain": true' in line:
                    continue
                if started_at is None:
                    m = _RE_TS.search(line)
                    if m:
                        started_at = _parse_ts(m.group(1))
                if '"type":"ai-title"' in line or '"type": "ai-title"' in line:
                    try:
                        title = json.loads(line).get("title") or title
                    except Exception:
                        pass
                    continue
                if '"type":"user"' in line or '"type": "user"' in line:
                    user_count += 1
                    if first_user_text is None:
                        try:
                            c = json.loads(line).get("message", {}).get("content")
                            if isinstance(c, str) and c.strip():
                                first_user_text = c.strip()
                        except Exception:
                            pass
                    continue
                if '"type":"assistant"' in line or '"type": "assistant"' in line:
                    mid_m = _RE_MSGID.search(line)
                    mid = mid_m.group(1) if mid_m else f"__line{user_count}"
                    slot = call_ids.setdefault(
                        mid, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
                    )
                    for key, rx in _RE_USAGE_NUM.items():
                        um = rx.search(line)
                        if um:
                            slot[key] = max(slot[key], int(um.group(1)))
                    if model is None:
                        mm = _RE_MODEL.search(line)
                        if mm and not mm.group(1).startswith("<"):
                            model = mm.group(1)
    except OSError:
        return None

    input_toks = sum(s["input"] + s["cache_read"] + s["cache_write"] for s in call_ids.values())
    output_toks = sum(s["output"] for s in call_ids.values())
    summary = {
        "title": title,
        "first_user_text": first_user_text,
        "model": model,
        "started_at": started_at,
        "user_count": user_count,
        "api_calls": len(call_ids),
        "input_tokens": input_toks,
        "output_tokens": output_toks,
        "mtime": st.st_mtime,
    }
    _SCAN_CACHE[str(path)] = (st.st_mtime, st.st_size, summary)
    return summary


def list_sessions(limit=150):
    candidates = []
    for proj, f in _iter_session_files():
        try:
            candidates.append((f.stat().st_mtime, proj, f))
        except OSError:
            continue
    candidates.sort(key=lambda c: -c[0])

    out = []
    # Scan at most ~2x limit files so one directory of empty stubs cannot
    # starve the list, without ever scanning the full multi-GB history.
    for mtime, proj, f in candidates[: max(limit * 2, 50)]:
        s = _scan_file(f)
        if not s or (s["user_count"] == 0 and s["api_calls"] == 0):
            continue
        title = s["title"] or (s["first_user_text"] or f.stem)[:80]
        out.append({
            "session_id": _sid(f.stem),
            "display_name": title,
            "platform": "claude-code",
            "origin": "user",
            "parent_session_id": None,
            "model": s["model"] or "",
            "message_count": s["user_count"] + s["api_calls"],
            "input_tokens": s["input_tokens"],
            "output_tokens": s["output_tokens"],
            "last_prompt_tokens": s["input_tokens"],
            "started_at": s["started_at"] or mtime,
            "updated_at": mtime,
            "archived": False,
            "cost_usd": 0,
            "harness": ID,
            "session_key": _project_label(proj),
        })
        if len(out) >= limit:
            break
    out.sort(key=lambda s: s.get("started_at") or 0, reverse=True)
    return out


# ---------------------------------------------------------------------------
# Full trace
# ---------------------------------------------------------------------------

def _find_file(bare: str) -> Path | None:
    for _, f in _iter_session_files():
        if f.stem == bare:
            return f
    return None


def _tool_calls_openai(blocks) -> list:
    out = []
    for p in blocks:
        if not isinstance(p, dict) or p.get("type") != "tool_use":
            continue
        args = p.get("input")
        raw = args if isinstance(args, str) else json.dumps(
            args or {}, ensure_ascii=False, default=str
        )
        out.append({
            "id": p.get("id"),
            "type": "function",
            "function": {"name": p.get("name") or "", "arguments": raw},
        })
    return out


def _parse_transcript(path: Path):
    """Return (messages, session_start_ctx, turn_ctx, meta_bits).

    messages       Hermes-shaped message dicts, in order
    session_start_ctx  [str] from SessionStart hooks
    turn_ctx       {user_message_index_in_messages: [str]} per-turn injected
                   context from UserPromptSubmit hooks
    """
    messages: list[dict] = []
    session_start_ctx: list[str] = []
    turn_ctx: dict[int, list[str]] = {}
    last_user_idx: int | None = None
    title = None
    version = None

    # streamed assistant chunks share message.id; merge into one call
    open_call: dict | None = None

    def flush_call():
        nonlocal open_call
        if not open_call:
            return
        c = open_call
        tcs = c["tool_calls"]
        messages.append({
            "id": len(messages) + 1,
            "role": "assistant",
            "content": "\n".join(c["text"]).strip(),
            "tool_call_id": None,
            "tool_calls": json.dumps(tcs) if tcs else None,
            "tool_name": None,
            "timestamp": c["ts"],
            "token_count": c["usage"].get("output_tokens"),
            "finish_reason": c["stop_reason"],
            "reasoning": "\n".join(c["thinking"]).strip() or None,
            "reasoning_content": None,
            "_usage": c["usage"],
            "_model": c["model"],
        })
        open_call = None

    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("isSidechain"):
                continue
            t = r.get("type")

            if t == "ai-title":
                title = r.get("title") or title
                continue

            if t == "attachment":
                a = r.get("attachment") or {}
                ev = a.get("hookEvent") or ""
                strs = _hook_context_strings(a)
                if not strs:
                    continue
                if ev == "SessionStart":
                    session_start_ctx.extend(strs)
                elif ev == "UserPromptSubmit":
                    # UserPromptSubmit attachments are written AFTER the user
                    # record they annotate — bind to the latest user message.
                    if last_user_idx is not None:
                        turn_ctx.setdefault(last_user_idx, []).extend(strs)
                continue

            if t == "assistant":
                m = r.get("message") or {}
                mid = m.get("id")
                if open_call and open_call["mid"] != mid:
                    flush_call()
                if not open_call:
                    open_call = {
                        "mid": mid, "text": [], "thinking": [], "tool_calls": [],
                        "usage": {}, "model": m.get("model"),
                        "stop_reason": None, "ts": _parse_ts(r.get("timestamp")),
                    }
                version = version or r.get("version")
                for p in m.get("content") or []:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "text" and p.get("text"):
                        open_call["text"].append(p["text"])
                    elif p.get("type") == "thinking" and p.get("thinking"):
                        open_call["thinking"].append(p["thinking"])
                    elif p.get("type") == "tool_use":
                        open_call["tool_calls"].extend(_tool_calls_openai([p]))
                usage = m.get("usage") or {}
                for k, v in usage.items():
                    if isinstance(v, int):
                        prev = open_call["usage"].get(k, 0)
                        open_call["usage"][k] = max(prev, v)
                if m.get("stop_reason"):
                    open_call["stop_reason"] = m["stop_reason"]
                continue

            if t == "user":
                flush_call()
                m = r.get("message") or {}
                content = m.get("content")
                ts = _parse_ts(r.get("timestamp"))
                blocks = content if isinstance(content, list) else None
                tool_results = [
                    p for p in (blocks or [])
                    if isinstance(p, dict) and p.get("type") == "tool_result"
                ]
                if tool_results:
                    for p in tool_results:
                        messages.append({
                            "id": len(messages) + 1,
                            "role": "tool",
                            "content": _flatten_text(p.get("content")),
                            "tool_call_id": p.get("tool_use_id"),
                            "tool_calls": None,
                            "tool_name": None,
                            "timestamp": ts,
                            "token_count": None,
                            "finish_reason": None,
                            "reasoning": None,
                            "reasoning_content": None,
                        })
                else:
                    text = _flatten_text(content)
                    if not text.strip():
                        continue
                    idx = len(messages)
                    messages.append({
                        "id": idx + 1,
                        "role": "user",
                        "content": text,
                        "tool_call_id": None,
                        "tool_calls": None,
                        "tool_name": None,
                        "timestamp": ts,
                        "token_count": None,
                        "finish_reason": None,
                        "reasoning": None,
                        "reasoning_content": None,
                    })
                    last_user_idx = idx
                continue

    flush_call()
    return messages, session_start_ctx, turn_ctx, {"title": title, "version": version}


def _prompt_stub(session_start_ctx: list[str], version: str | None) -> str:
    lines = [
        "[Claude Code compiled system prompt is not persisted in the transcript.]",
        "Claude Code assembles its system prompt (identity, tool schemas, CLAUDE.md,",
        "memory index) at runtime and stores only the conversation in the session",
        "jsonl. Hook-injected context IS captured and shown below; system-reminder",
        "blocks (CLAUDE.md, memories) ride inside the user messages verbatim.",
        f"Claude Code version: {version or '?'}",
    ]
    if session_start_ctx:
        lines += ["", "SessionStart hook context (injected at session start):", ""]
        lines.append("\n\n".join(session_start_ctx))
    return "\n".join(lines)


def _msg_to_assembled(m: dict) -> dict:
    role = m.get("role")
    if role == "assistant":
        out = {"role": "assistant", "content": m.get("content") or ""}
        raw = m.get("tool_calls")
        if raw:
            try:
                tcs = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                tcs = None
            if tcs:
                out["tool_calls"] = tcs
        return out
    if role == "tool":
        return {
            "role": "tool",
            "content": m.get("content") or "",
            "tool_call_id": m.get("tool_call_id"),
        }
    return {"role": role or "user", "content": m.get("content") or ""}


def _synthesize_snapshots(messages, system_prompt, session_start_ctx, turn_ctx):
    """prompt_snapshots-shaped groups: one group per user turn, one call per
    merged assistant message, with REAL per-call provider usage."""
    groups = []
    history = []
    turn_no = 0
    current_calls = []
    current_block = None
    first_turn = True

    def close_turn():
        nonlocal current_calls
        if current_calls:
            groups.append(current_calls)
        current_calls = []

    for idx, m in enumerate(messages):
        role = m.get("role")
        if role == "user":
            close_turn()
            turn_no += 1
            ctx = list(turn_ctx.get(idx) or [])
            if first_turn and session_start_ctx:
                ctx = session_start_ctx + ctx
            first_turn = False
            current_block = "\n\n".join(ctx) if ctx else None
            history.append({"role": "user", "content": m.get("content") or ""})
        elif role == "assistant":
            usage = m.get("_usage") or {}
            cache_read = usage.get("cache_read_input_tokens") or 0
            cache_write = usage.get("cache_creation_input_tokens") or 0
            raw_input = usage.get("input_tokens") or 0
            assembled = [{"role": "system", "content": system_prompt}] + history
            current_calls.append({
                "id": len(groups) * 100 + len(current_calls) + 1,
                "message_id": m.get("id"),
                "turn_id": turn_no or 1,
                "api_call_index": len(current_calls) + 1,
                "created_at": m.get("timestamp"),
                "honcho_block": current_block if not current_calls else None,
                "honcho_tokens": (len(current_block) // 4) if (current_block and not current_calls) else None,
                "total_input_tokens": raw_input + cache_read + cache_write,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
                "model": m.get("_model"),
                "assembled_prompt": json.dumps(assembled, ensure_ascii=False, default=str),
            })
            history.append(_msg_to_assembled(m))
        elif role == "tool":
            history.append(_msg_to_assembled(m))
    close_turn()
    return groups


def load_trace_parts(session_id: str):
    bare = _bare_id(session_id)
    path = _find_file(bare)
    if path is None:
        return None
    messages, ss_ctx, turn_ctx, bits = _parse_transcript(path)
    if not messages:
        return None
    system_prompt = _prompt_stub(ss_ctx, bits.get("version"))

    usage_msgs = [m for m in messages if m.get("role") == "assistant"]
    in_toks = sum(
        (m["_usage"].get("input_tokens") or 0)
        + (m["_usage"].get("cache_read_input_tokens") or 0)
        + (m["_usage"].get("cache_creation_input_tokens") or 0)
        for m in usage_msgs
    )
    out_toks = sum(m["_usage"].get("output_tokens") or 0 for m in usage_msgs)
    cache_read = sum(m["_usage"].get("cache_read_input_tokens") or 0 for m in usage_msgs)
    cache_write = sum(m["_usage"].get("cache_creation_input_tokens") or 0 for m in usage_msgs)
    timestamps = [m.get("timestamp") for m in messages if m.get("timestamp")]

    first_user = next((m for m in messages if m.get("role") == "user"), None)
    title = bits.get("title") or ((first_user or {}).get("content") or bare)[:80]

    meta = {
        "id": _sid(bare),
        "title": title,
        "source": "claude-code",
        "model": next((m.get("_model") for m in usage_msgs if m.get("_model")), None),
        "system_prompt": system_prompt,
        "started_at": min(timestamps) if timestamps else None,
        "ended_at": max(timestamps) if timestamps else None,
        "message_count": len(messages),
        "input_tokens": in_toks,
        "output_tokens": out_toks,
        "estimated_cost_usd": 0,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": None,
        "actual_cost_usd": None,
        "api_call_count": len(usage_msgs),
        "parent_session_id": None,
        "harness": ID,
        "session_key": _project_label(path.parent.name),
        "prompt_captured": bool(ss_ctx),
        "origin": "user",
    }
    snapshots = _synthesize_snapshots(messages, system_prompt, ss_ctx, turn_ctx)
    return _sid(bare), meta, messages, snapshots, system_prompt


def available() -> bool:
    return PROJECTS_DIR.exists()


load_sessions = list_sessions
