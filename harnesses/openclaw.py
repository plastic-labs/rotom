#!/usr/bin/env python3
"""OpenClaw session adapter for Rotom.

OpenClaw's live store is NOT a Hermes-style state.db. Per agent it writes:

  ~/.openclaw/agents/<id>/sessions/sessions.json     index + systemPromptReport
  ~/.openclaw/agents/<id>/sessions/<uuid>.jsonl      transcript (user/assistant/tool)
  ~/.openclaw/agents/<id>/sessions/<uuid>.trajectory.jsonl   runtime events (truncated)

The compiled system prompt is rebuilt every run and is NOT kept. Trajectory
replaces any string over 32k chars with a stub (`truncated: true`) — so the
~34k system prompt is absent from the sidecar. sessions.json only stores
char counts + sha256.

What Rotom can show without a capture plugin:
  - the jsonl transcript (exact user / assistant / tool calls + results)
  - per-call INPUT reconstructed from that transcript (exact conversation
    bytes, minus the compiled system prompt)
  - a stub system-prompt layer with the run's reported size/hash and the
    workspace files that were injected

What the rotom-capture OpenClaw plugin adds (llm_input / llm_output hooks):
  ~/.openclaw/rotom-capture/<sessionId>.jsonl
  full systemPrompt + historyMessages + tools + usage, per model call.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path


SID_PREFIX = "openclaw:"
ID = "openclaw"
LABEL = "OpenClaw"
COLOR = "#e85d5d"
PREFIX = SID_PREFIX

PROMPT_MARKERS = [
    ("Capture note", "[OpenClaw compiled system prompt was not persisted"),
    ("Tooling", "## Tooling"),
    ("Tool Call Style", "## Tool Call Style"),
    ("Execution Bias", "## Execution Bias"),
    ("Safety", "## Safety"),
    ("OpenClaw Control", "## OpenClaw Control"),
    ("Skills", "## Skills"),
    ("Memory", ["## Memory Recall", "## Memory"]),
    ("Workspace", ["## Workspace Files", "## Workspace"]),
    ("Project Context", ["# Project Context", "# Dynamic Project Context"]),
    ("Messaging", "## Messaging"),
    ("Heartbeats", "## Heartbeats"),
    ("Runtime", "## Runtime"),
]

OPENCLAW_HOME = Path(os.environ.get("OPENCLAW_HOME", Path.home() / ".openclaw"))
CAPTURE_DIR = Path(
    os.environ.get("ROTOM_OPENCLAW_CAPTURE", OPENCLAW_HOME / "rotom-capture")
)


def _agents_root() -> Path:
    return Path(os.environ.get("OPENCLAW_AGENTS", OPENCLAW_HOME / "agents"))


def _to_sec(t):
    if t is None:
        return None
    try:
        n = float(t)
    except (TypeError, ValueError):
        return None
    return n / 1000.0 if n > 1e12 else n


def _parse_ts(ts):
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return _to_sec(ts)
    if isinstance(ts, str):
        s = ts.strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s).timestamp()
        except Exception:
            try:
                return _to_sec(float(s))
            except Exception:
                return None
    return None


def _bare_id(session_id: str) -> str:
    if session_id.startswith(SID_PREFIX):
        return session_id[len(SID_PREFIX):]
    return session_id


def _sid(bare: str) -> str:
    return f"{SID_PREFIX}{bare}"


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
                t = p.get("type")
                if t == "thinking":
                    continue
                if "text" in p:
                    parts.append(str(p.get("text") or ""))
                elif t in ("toolCall", "tool_use", "tool_call"):
                    continue
        return "\n".join(x for x in parts if x)
    return str(content)


def _thinking(content) -> str:
    if not isinstance(content, list):
        return ""
    bits = []
    for p in content:
        if isinstance(p, dict) and p.get("type") == "thinking":
            bits.append(str(p.get("thinking") or p.get("text") or ""))
    return "\n".join(x for x in bits if x)


def _tool_calls_openai(content) -> list:
    """OpenClaw assistant content blocks → OpenAI-shaped tool_calls list."""
    if not isinstance(content, list):
        return []
    out = []
    for p in content:
        if not isinstance(p, dict):
            continue
        if p.get("type") not in ("toolCall", "tool_call", "tool_use"):
            continue
        args = p.get("arguments")
        if args is None:
            args = p.get("input")
        if isinstance(args, str):
            raw = args
        elif args is None:
            raw = ""
        else:
            raw = json.dumps(args, ensure_ascii=False, default=str)
        out.append({
            "id": p.get("id"),
            "type": "function",
            "function": {
                "name": p.get("name") or "",
                "arguments": raw,
            },
        })
    return out


def _iter_agent_dirs():
    root = _agents_root()
    if not root.exists():
        return
    for d in sorted(root.iterdir()):
        sess = d / "sessions"
        if sess.is_dir():
            yield d.name, sess


def _classify(session_key: str, rec: dict) -> tuple[str, str]:
    """Return (origin, platform)."""
    key = (session_key or "").lower()
    channel = (rec.get("channel") or rec.get("lastChannel") or "").lower()
    chat = (rec.get("chatType") or "").lower()
    if "cron" in key or "heartbeat" in key:
        return "cron", channel or "openclaw"
    if "discord" in key or channel == "discord":
        return "user", "discord"
    if key.endswith(":main") or chat == "direct":
        return "user", "openclaw"
    if channel:
        return "user", channel
    return "user", "openclaw"


def _prompt_stub(rec: dict, tools: list | None) -> str:
    report = rec.get("systemPromptReport") or {}
    sp = report.get("systemPrompt") or {}
    files = report.get("injectedWorkspaceFiles") or []
    lines = [
        "[OpenClaw compiled system prompt was not persisted for this run.]",
        "OpenClaw rebuilds the system prompt every run and writes only a size/hash",
        "into sessions.json. The trajectory sidecar truncates strings over 32k chars,",
        "so the compiled prompt never lands on disk unless rotom-capture is installed.",
        "",
        f"Reported size: {sp.get('chars') or '?'} chars",
        f"sha256: {sp.get('hash') or '?'}",
        f"projectContextChars: {sp.get('projectContextChars')}",
        f"nonProjectContextChars: {sp.get('nonProjectContextChars')}",
        f"generatedAt: {report.get('generatedAt')}",
        f"workspaceDir: {report.get('workspaceDir')}",
        "",
        "## Workspace files injected at this run",
    ]
    if not files:
        lines.append("(none recorded)")
    for f in files:
        flag = " TRUNCATED" if f.get("truncated") else ""
        missing = " MISSING" if f.get("missing") else ""
        lines.append(
            f"- {f.get('name')}: raw {f.get('rawChars')} → injected "
            f"{f.get('injectedChars')}{flag}{missing}"
        )
    skills = ((report.get("skills") or {}).get("entries")) or []
    if skills:
        lines += ["", "## Skills listed in the prompt (metadata only; SKILL.md loaded on demand)"]
        for s in skills:
            lines.append(f"- {s.get('name')} ({s.get('blockChars')} chars)")
    if tools:
        lines += ["", "## Tools sent this run (JSON schemas ride alongside the prompt, not in it)"]
        for t in tools:
            if isinstance(t, dict) and t.get("name"):
                desc = (t.get("description") or "").split("\n", 1)[0][:120]
                lines.append(f"- {t.get('name')}: {desc}".rstrip(": "))
    lines += [
        "",
        "Install/enable the rotom-capture OpenClaw plugin and restart OpenClaw",
        "to persist the exact compiled system prompt on later turns.",
        "Conversation messages below are the jsonl transcript as stored.",
    ]
    return "\n".join(lines)


def _load_index(sess_dir: Path) -> dict:
    p = sess_dir / "sessions.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _load_trajectory_tools_and_prompts(sess_dir: Path, session_file: str) -> dict:
    """Map runId -> {tools, prompt, ts} from the trajectory sidecar, if present."""
    stem = Path(session_file).name
    if stem.endswith(".jsonl"):
        stem = stem[: -len(".jsonl")]
    traj = sess_dir / f"{stem}.trajectory.jsonl"
    # topic sessions keep the uuid as sessionId but file is uuid-topic-….jsonl
    if not traj.exists():
        # try uuid-only
        uuid = stem.split("-topic-")[0] if "-topic-" in stem else stem
        alt = sess_dir / f"{uuid}.trajectory.jsonl"
        if alt.exists():
            traj = alt
    out = {}
    if not traj.exists():
        return out
    try:
        with traj.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("type") != "context.compiled":
                    continue
                rid = ev.get("runId") or ""
                data = ev.get("data") or {}
                tools = data.get("tools") if isinstance(data.get("tools"), list) else []
                out[rid] = {
                    "tools": tools,
                    "prompt": data.get("prompt") or "",
                    "ts": ev.get("ts"),
                }
    except Exception:
        return out
    return out


def _jsonl_path(sess_dir: Path, rec: dict) -> Path | None:
    sf = rec.get("sessionFile")
    if sf:
        p = Path(sf)
        if p.exists():
            return p
        # sessionFile may be from another machine; try basename in this dir
        alt = sess_dir / p.name
        if alt.exists():
            return alt
    sid = rec.get("sessionId")
    if not sid:
        return None
    direct = sess_dir / f"{sid}.jsonl"
    if direct.exists():
        return direct
    # topic files: {uuid}-topic-{id}.jsonl
    matches = list(sess_dir.glob(f"{sid}*.jsonl"))
    matches = [m for m in matches if not m.name.endswith(".trajectory.jsonl")]
    return matches[0] if matches else None


def load_jsonl_messages(path: Path) -> list[dict]:
    """Parse an OpenClaw session jsonl into Hermes-shaped message dicts."""
    messages = []
    if not path or not path.exists():
        return messages
    n = 0
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") != "message":
                continue
            m = ev.get("message") or {}
            role = m.get("role")
            ts = _parse_ts(m.get("timestamp") or ev.get("timestamp"))
            n += 1
            if role == "user":
                messages.append({
                    "id": n,
                    "role": "user",
                    "content": _flatten_text(m.get("content")),
                    "tool_call_id": None,
                    "tool_calls": None,
                    "tool_name": None,
                    "timestamp": ts,
                    "token_count": None,
                    "finish_reason": None,
                    "reasoning": None,
                    "reasoning_content": None,
                })
            elif role == "assistant":
                content = m.get("content")
                tcs = _tool_calls_openai(content)
                usage = m.get("usage") or {}
                messages.append({
                    "id": n,
                    "role": "assistant",
                    "content": _flatten_text(content),
                    "tool_call_id": None,
                    "tool_calls": json.dumps(tcs) if tcs else None,
                    "tool_name": None,
                    "timestamp": ts,
                    "token_count": usage.get("output") or usage.get("totalTokens"),
                    "finish_reason": m.get("stopReason") or ev.get("stopReason"),
                    "reasoning": _thinking(content) or None,
                    "reasoning_content": None,
                    "_usage": usage,
                    "_model": m.get("model"),
                })
            elif role in ("toolResult", "tool_result", "tool"):
                content = m.get("content")
                messages.append({
                    "id": n,
                    "role": "tool",
                    "content": _flatten_text(content),
                    "tool_call_id": m.get("toolCallId") or m.get("tool_call_id"),
                    "tool_calls": None,
                    "tool_name": m.get("toolName") or m.get("tool_name"),
                    "timestamp": ts,
                    "token_count": None,
                    "finish_reason": None,
                    "reasoning": None,
                    "reasoning_content": None,
                })
    return messages


def _load_capture(bare_id: str) -> list[dict]:
    p = CAPTURE_DIR / f"{bare_id}.jsonl"
    if not p.exists():
        return []
    rows = []
    try:
        with p.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return rows


def _captured_system_for_turn(capture_rows: list, user_text: str, turn_index: int) -> str | None:
    inputs = [r for r in capture_rows if r.get("type") == "llm_input"]
    if not inputs:
        return None
    if user_text:
        for r in inputs:
            if (r.get("prompt") or "").strip() == (user_text or "").strip():
                sp = r.get("systemPrompt")
                if isinstance(sp, str) and sp.strip():
                    return sp
    if 0 <= turn_index < len(inputs):
        sp = inputs[turn_index].get("systemPrompt")
        if isinstance(sp, str) and sp.strip():
            return sp
    # last captured prompt in the session is better than nothing
    for r in reversed(inputs):
        sp = r.get("systemPrompt")
        if isinstance(sp, str) and sp.strip():
            return sp
    return None


def _captured_calls_for_turn(capture_rows: list, user_text: str, turn_index: int) -> list[dict]:
    """If llm_input fired per API call, return those rows for this user turn."""
    inputs = [r for r in capture_rows if r.get("type") == "llm_input"]
    outputs = [r for r in capture_rows if r.get("type") == "llm_output"]
    out_by_run = {}
    for o in outputs:
        out_by_run.setdefault(o.get("runId"), []).append(o)
    matched = []
    if user_text:
        matched = [r for r in inputs if (r.get("prompt") or "").strip() == (user_text or "").strip()]
    if not matched and 0 <= turn_index < len(inputs):
        # one input per user-turn (OpenClaw default): take that one
        matched = [inputs[turn_index]]
    calls = []
    for i, inp in enumerate(matched):
        usage = {}
        model = inp.get("model")
        outs = out_by_run.get(inp.get("runId")) or []
        if i < len(outs):
            usage = outs[i].get("usage") or {}
            model = outs[i].get("model") or model
        elif outs:
            usage = outs[-1].get("usage") or {}
        hist = inp.get("historyMessages") if isinstance(inp.get("historyMessages"), list) else []
        prompt = inp.get("prompt") or ""
        assembled = []
        sp = inp.get("systemPrompt")
        if isinstance(sp, str) and sp:
            assembled.append({"role": "system", "content": sp})
        for h in hist:
            if isinstance(h, dict):
                assembled.append(h)
        if prompt:
            assembled.append({"role": "user", "content": prompt})
        calls.append({
            "id": i + 1,
            "message_id": None,
            "turn_id": turn_index + 1,
            "api_call_index": i + 1,
            "created_at": None,
            "honcho_block": None,
            "honcho_tokens": None,
            "total_input_tokens": usage.get("input") or usage.get("total"),
            "cache_read_tokens": usage.get("cacheRead"),
            "cache_write_tokens": usage.get("cacheWrite"),
            "model": model,
            "assembled_prompt": json.dumps(assembled, ensure_ascii=False, default=str),
        })
    return calls


def _synthesize_snapshots(messages: list, system_prompt: str, capture_rows: list) -> list:
    """Build prompt_snapshots-shaped groups (one group per user turn).

    Prefer captured llm_input payloads when they exist for the turn; otherwise
    reconstruct assembled INPUT from the jsonl transcript + system_prompt stub
    or captured system prompt.
    """
    # Split into turns: user message + following assistant/tool until next user.
    turns = []
    cur = None
    for m in messages:
        if m.get("role") == "user":
            if cur:
                turns.append(cur)
            cur = {"user": m, "msgs": []}
        else:
            if cur is None:
                cur = {"user": None, "msgs": []}
            cur["msgs"].append(m)
    if cur:
        turns.append(cur)

    groups = []
    # Running openai-shaped transcript (no system) — this is what later calls replay.
    history = []
    for ti, turn in enumerate(turns):
        user = turn["user"]
        user_text = (user or {}).get("content") or ""
        captured = _captured_calls_for_turn(capture_rows, user_text, ti)
        # If capture produced more than one call, trust it as the assembled payloads.
        if len(captured) > 1:
            groups.append(captured)
            # still advance history from jsonl so later synthesized turns work
            if user:
                history.append({"role": "user", "content": user_text})
            for m in turn["msgs"]:
                history.append(_msg_to_assembled(m))
            continue

        sys_text = None
        if captured:
            # captured a single run-level input — steal its system prompt
            try:
                arr = json.loads(captured[0]["assembled_prompt"])
                if arr and arr[0].get("role") == "system":
                    sys_text = arr[0].get("content")
            except Exception:
                sys_text = None
        if not sys_text:
            sys_text = _captured_system_for_turn(capture_rows, user_text, ti) or system_prompt

        # Per API call = each assistant message in this turn.
        if user:
            history.append({"role": "user", "content": user_text})
        calls = []
        call_i = 0
        for m in turn["msgs"]:
            if m.get("role") == "assistant":
                call_i += 1
                assembled = [{"role": "system", "content": sys_text}] if sys_text else []
                assembled.extend(history)
                usage = m.get("_usage") or {}
                calls.append({
                    "id": call_i,
                    "message_id": m.get("id"),
                    "turn_id": ti + 1,
                    "api_call_index": call_i,
                    "created_at": m.get("timestamp"),
                    "honcho_block": None,
                    "honcho_tokens": None,
                    "total_input_tokens": usage.get("input") or usage.get("totalTokens"),
                    "cache_read_tokens": usage.get("cacheRead"),
                    "cache_write_tokens": usage.get("cacheWrite"),
                    "model": m.get("_model"),
                    "assembled_prompt": json.dumps(assembled, ensure_ascii=False, default=str),
                })
                history.append(_msg_to_assembled(m))
            elif m.get("role") == "tool":
                history.append(_msg_to_assembled(m))
        if not calls and captured:
            calls = captured
        groups.append(calls)
    return groups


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
            "name": m.get("tool_name"),
        }
    return {"role": role or "user", "content": m.get("content") or ""}


def load_sessions(limit=150) -> list[dict]:
    out = []
    for agent_id, sess_dir in _iter_agent_dirs():
        index = _load_index(sess_dir)
        for key, rec in index.items():
            if not isinstance(rec, dict):
                continue
            bare = rec.get("sessionId")
            if not bare:
                continue
            jp = _jsonl_path(sess_dir, rec)
            # skip sessions with no transcript
            msg_count = 0
            if jp and jp.exists():
                try:
                    msg_count = sum(1 for line in jp.open() if '"type":"message"' in line or '"type": "message"' in line)
                except Exception:
                    msg_count = 0
            if msg_count == 0:
                continue
            origin, platform = _classify(key, rec)
            started = _to_sec(rec.get("sessionStartedAt") or rec.get("startedAt"))
            ended = _to_sec(rec.get("endedAt") or rec.get("updatedAt"))
            title = rec.get("displayName") or key
            out.append({
                "session_id": _sid(bare),
                "display_name": title,
                "platform": platform,
                "origin": origin,
                "parent_session_id": None,
                "model": rec.get("model") or "",
                "message_count": msg_count,
                "input_tokens": rec.get("inputTokens") or rec.get("totalTokens") or 0,
                "output_tokens": rec.get("outputTokens") or 0,
                "last_prompt_tokens": rec.get("inputTokens") or 0,
                "started_at": started,
                "updated_at": ended or started,
                "archived": False,
                "cost_usd": rec.get("estimatedCostUsd") or 0,
                "harness": "openclaw",
                "agent_id": agent_id,
                "session_key": key,
            })
    out.sort(key=lambda s: s.get("started_at") or 0, reverse=True)
    return out[:limit]


def load_trace_parts(session_id: str):
    """Return (session_id, meta, messages, snapshots, system_prompt) or None."""
    bare = _bare_id(session_id)
    found = None
    sess_dir = None
    agent_id = None
    session_key = None
    rec = None
    for aid, sdir in _iter_agent_dirs():
        index = _load_index(sdir)
        for key, r in index.items():
            if isinstance(r, dict) and r.get("sessionId") == bare:
                found = r
                sess_dir = sdir
                agent_id = aid
                session_key = key
                rec = r
                break
        if found:
            break
    if not found or sess_dir is None:
        return None
    jp = _jsonl_path(sess_dir, rec)
    messages = load_jsonl_messages(jp) if jp else []
    if not messages:
        return None
    traj = _load_trajectory_tools_and_prompts(sess_dir, rec.get("sessionFile") or "")
    # tools from the latest compiled context
    tools = []
    if traj:
        last = list(traj.values())[-1]
        tools = last.get("tools") or []
    capture_rows = _load_capture(bare)
    captured_sys = None
    for r in reversed(capture_rows):
        if r.get("type") == "llm_input" and isinstance(r.get("systemPrompt"), str) and r["systemPrompt"].strip():
            captured_sys = r["systemPrompt"]
            break
    system_prompt = captured_sys or _prompt_stub(rec, tools)
    origin, platform = _classify(session_key, rec)
    in_tok = rec.get("inputTokens") or 0
    out_tok = rec.get("outputTokens") or 0
    cache_read = rec.get("cacheRead") or 0
    cache_write = rec.get("cacheWrite") or 0
    meta = {
        "id": _sid(bare),
        "title": rec.get("displayName") or session_key,
        "source": platform,
        "model": rec.get("model"),
        "system_prompt": system_prompt,
        "started_at": _to_sec(rec.get("sessionStartedAt") or rec.get("startedAt")),
        "ended_at": _to_sec(rec.get("endedAt") or rec.get("updatedAt")),
        "message_count": len(messages),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "estimated_cost_usd": rec.get("estimatedCostUsd") or 0,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": None,
        "actual_cost_usd": rec.get("estimatedCostUsd"),
        "api_call_count": sum(1 for m in messages if m.get("role") == "assistant"),
        "parent_session_id": None,
        "harness": "openclaw",
        "session_key": session_key,
        "agent_id": agent_id,
        "prompt_captured": bool(captured_sys),
    }
    snapshots = _synthesize_snapshots(messages, system_prompt, capture_rows)
    return _sid(bare), meta, messages, snapshots, system_prompt


def available() -> bool:
    return _agents_root().exists()


list_sessions = load_sessions
