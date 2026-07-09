#!/usr/bin/env python3
"""
Context Trace Viewer — stateful backend for Hermes session traces.

Reads from the LIVE Hermes session store: ~/.hermes/state.db (SQLite).
The old .jsonl files stopped being written in May 2026; everything since
lives in state.db (sessions + messages tables). This backend reads that.

PREREQUISITE: Hermes Agent installed and used at least once, so that
~/.hermes/state.db exists with some sessions in it. With no DB, the server
still starts but /sessions returns empty.

Endpoints:
  GET /            -> the viewer HTML
  GET /sessions    -> recent sessions (id, title, model, tokens, times)
  GET /trace/<id>  -> { session_id, meta, system_prompt, turn_count, turns[] }
  GET /token       -> TV bearer token (for the share button)
  GET /health      -> { status: ok }

Run:
  python3 server.py
Then open http://localhost:32850/   (no other process required)

Config via env vars (all optional, sane localhost defaults):
  PORT       listen port                       (default 32850)
  HOST       bind address                      (default 0.0.0.0)
  STATE_DB   path to Hermes state.db           (default ~/.hermes/state.db)
  TV_BASE    Television base URL for theming   (default http://127.0.0.1:32848)
  TV_TOKEN   path to TV bearer token file      (default ~/.television/state/token)

Theming is OPTIONAL: if no Television instance is reachable at TV_BASE the
page falls back to its own built-in dark theme. Nothing breaks without TV.
"""

import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, unquote
from pathlib import Path

# TV serves the *active* canonical theme stylesheet here. We proxy it so this
# URL-artifact page (served off our own port, outside TV's bundle pipeline) can
# still inherit live honcho tokens. Cached briefly so a theme flip propagates.
# OPTIONAL: if TV isn't running, theming falls back to the page's built-in dark
# theme — nothing else depends on it.
TV_BASE = os.environ.get("TV_BASE", "http://127.0.0.1:32848")
_CANON_CACHE = {"body": b"", "ts": 0.0}
_CANON_TTL = 20  # seconds

HERMES_HOME = Path.home() / ".hermes"
STATE_DB = Path(os.environ.get("STATE_DB", HERMES_HOME / "state.db"))
TV_TOKEN = Path(os.environ.get("TV_TOKEN", Path.home() / ".television" / "state" / "token"))

PORT = int(os.environ.get("PORT", 32850))
HOST = os.environ.get("HOST", "127.0.0.1")


def _connect():
    """Read-only connection to the live state DB (won't block the writer)."""
    if not STATE_DB.exists():
        raise FileNotFoundError(
            f"Hermes state DB not found at {STATE_DB}. Install Hermes Agent and "
            f"run at least one session, or set STATE_DB to point at your state.db."
        )
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _classify_origin(source, parent_session_id):
    """Classify who actually initiated a session, for visual hierarchy.

    The 'user' messages in a session were not necessarily typed by Vince:
      - subagent  : delegated task (has a parent_session_id) — the 'user'
                    message is the goal the PARENT agent wrote, not Vince.
      - cron      : a scheduled job kicked it off, no human in the loop.
      - cli       : a one-shot `hermes chat -q ...` (often a test/automation).
      - acp       : IDE / ACP-driven.
      - user      : a real interactive session Vince drove (discord, etc.).
    parent_session_id wins over source: a delegated subagent can carry any
    source string but is still a subagent.
    """
    if parent_session_id:
        return "subagent"
    s = (source or "").lower()
    if s == "cron" or s.startswith("cron"):
        return "cron"
    if s == "cli":
        return "cli"
    if s == "acp":
        return "acp"
    return "user"


def _lookup_title(session_id):
    """Resolve a session's title (for showing a subagent's parent), or None."""
    if not session_id:
        return None
    con = _connect()
    try:
        r = con.execute(
            "SELECT title FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return (r["title"] if r else None)
    except Exception:
        return None
    finally:
        con.close()


def load_sessions(limit=150):
    """Recent, non-archived sessions that actually have messages."""
    con = _connect()
    try:
        rows = con.execute(
            """
            SELECT s.id, s.source, s.model, s.title,
                   s.started_at, s.ended_at, s.message_count,
                   s.input_tokens, s.output_tokens,
                   s.estimated_cost_usd, s.archived, s.parent_session_id
            FROM sessions s
            WHERE s.message_count > 0
            ORDER BY s.started_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "session_id": r["id"],
                "display_name": (r["title"] or r["id"]),
                "platform": r["source"],
                "origin": _classify_origin(r["source"], r["parent_session_id"]),
                "parent_session_id": r["parent_session_id"],
                "model": r["model"],
                "message_count": r["message_count"],
                "input_tokens": r["input_tokens"] or 0,
                "output_tokens": r["output_tokens"] or 0,
                "last_prompt_tokens": r["input_tokens"] or 0,
                "started_at": r["started_at"],
                "updated_at": r["ended_at"] or r["started_at"],
                "archived": bool(r["archived"]),
                "cost_usd": r["estimated_cost_usd"] or 0,
            })
        return out
    finally:
        con.close()


def load_session_meta(session_id):
    con = _connect()
    try:
        r = con.execute(
            """
            SELECT id, source, model, title, system_prompt,
                   started_at, ended_at, message_count,
                   input_tokens, output_tokens, estimated_cost_usd,
                   cache_read_tokens, cache_write_tokens, reasoning_tokens,
                   actual_cost_usd, api_call_count, parent_session_id
            FROM sessions WHERE id = ?
            """,
            (session_id,),
        ).fetchone()
        if not r:
            return None
        return dict(r)
    finally:
        con.close()


def _parse_tool_calls(raw):
    if not raw:
        return []
    try:
        tc = json.loads(raw)
        return tc if isinstance(tc, list) else []
    except Exception:
        return []


def load_messages(session_id):
    con = _connect()
    try:
        rows = con.execute(
            """
            SELECT id, role, content, tool_call_id, tool_calls, tool_name,
                   timestamp, token_count, finish_reason, reasoning,
                   reasoning_content
            FROM messages
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def load_prompt_snapshots(session_id):
    """Load ALL per-API-call snapshots, grouped by turn, in order.

    Within a single user-turn Hermes makes one API call per round-trip to the
    model (each tool call triggers another call with the growing transcript).
    Each call has its OWN assembled_prompt — a genuinely different payload sent
    to the LLM — so we keep every one, grouped by turn_id and ordered by
    api_call_index (id as tiebreak).

    Returns a list of turn-groups in chronological order; each group is a list
    of snapshot dicts (the calls for that turn). The i-th group lines up with
    the i-th parsed turn. The table only has rows when Hermes ran with
    trace.capture_honcho on, so this returns [] gracefully on older sessions or
    a missing table.
    """
    con = _connect()
    try:
        # Guard: table may not exist on very old viewer DBs.
        has = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='prompt_snapshots'"
        ).fetchone()
        if not has:
            return []
        rows = con.execute(
            """
            SELECT id, message_id, turn_id, api_call_index, created_at,
                   honcho_block, honcho_tokens, total_input_tokens,
                   cache_read_tokens, cache_write_tokens, model,
                   assembled_prompt
            FROM prompt_snapshots
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
        # Group by turn_id, preserving first-seen order. A null turn_id gets its
        # own singleton group keyed by row id so it still renders.
        groups = {}
        order = []
        for r in rows:
            d = dict(r)
            tid = d.get("turn_id")
            key = tid if tid else f"__call_{d['id']}"
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(d)
        # Sort each group's calls by api_call_index (fall back to id).
        for key in groups:
            groups[key].sort(key=lambda d: (
                d.get("api_call_index") if d.get("api_call_index") is not None else 0,
                d.get("id") or 0,
            ))
        return [groups[k] for k in order]
    finally:
        con.close()


def parse_turns(messages):
    """Group ordered messages into logical turns.

    A turn = one user message + every assistant/tool message that follows it
    until the next user message (or end). Sessions that begin mid-stream
    (resumes / interrupted turns) get a leading turn with user=None.

    Returns a list of turns, each: {"user": <msg|None>, "msgs": [<msg>...]}
    where "msgs" preserves the full chronological assistant/tool sequence.
    """
    turns = []
    current = None

    def fresh():
        return {"user": None, "msgs": []}

    for m in messages:
        role = m.get("role")
        if role == "user":
            if current and (current["user"] or current["msgs"]):
                turns.append(current)
            current = fresh()
            current["user"] = m
        elif role in ("assistant", "tool"):
            if current is None:
                current = fresh()
            current["msgs"].append(m)

    if current and (current["user"] or current["msgs"]):
        turns.append(current)
    return turns


def _summarize_tool_calls(assistant_msg):
    """Extract the assistant's tool calls as {name, arguments} dicts, keyed by call_id."""
    tcs = _parse_tool_calls(assistant_msg.get("tool_calls"))
    out = []
    for tc in tcs:
        fn = (tc.get("function") or {})
        out.append({
            "call_id": tc.get("call_id") or tc.get("id"),
            "name": fn.get("name", "?"),
            "arguments": fn.get("arguments", ""),
        })
    return out


def _pretty_args(name, args):
    """Pull the human-meaningful payload out of a tool call's JSON arguments."""
    if not args:
        return ""
    try:
        d = json.loads(args)
    except Exception:
        return args if isinstance(args, str) else str(args)
    if not isinstance(d, dict):
        return str(d)
    # surface the most useful single field per tool, else compact JSON
    for key in ("command", "query", "path", "url", "pattern", "code", "goal", "text", "expression"):
        if key in d and isinstance(d[key], str) and d[key].strip():
            return d[key]
    return json.dumps(d, ensure_ascii=False)


def _arg_fields(args):
    """Break a tool call's JSON arguments into ordered per-key fields so the
    TOOLS lane can render the actual input to the tool readably AND weight the
    heavy ones (e.g. a write_file `content` field that replays every call).

    Returns a list of {key, value, chars, is_str}. Non-dict / unparseable args
    return a single synthetic field so the raw payload is still shown.
    """
    if not args:
        return []
    try:
        d = json.loads(args)
    except Exception:
        s = args if isinstance(args, str) else str(args)
        return [{"key": "(raw)", "value": s, "chars": len(s), "is_str": True}]
    if not isinstance(d, dict):
        s = json.dumps(d, ensure_ascii=False)
        return [{"key": "(value)", "value": s, "chars": len(s), "is_str": False}]
    fields = []
    for k, v in d.items():
        if isinstance(v, str):
            val, is_str = v, True
        else:
            val, is_str = json.dumps(v, ensure_ascii=False, default=str), False
        fields.append({"key": k, "value": val, "chars": len(val), "is_str": is_str})
    return fields


def _prior_preview(role, content, timestamp, tool=None):
    """Compact, truncated preview of a prior-context message for the history lane.

    Multimodal content is reduced to text; long strings clipped so the
    accumulated prior-history payload stays small even on 200-message sessions.
    """
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text", "")))
            elif isinstance(p, dict):
                parts.append("[image]")
        text = " ".join(parts)
    else:
        text = "" if content is None else str(content)
    text = text.strip()
    clipped = text[:240] + ("…" if len(text) > 240 else "")
    return {
        "role": role,            # user | assistant | tool_call | tool_result
        "tool": tool,
        "text": clipped,
        "chars": len(text),
        "timestamp": timestamp,
    }


def _normalize_content(content):
    """Flatten an OpenAI/Anthropic message 'content' to plain text.

    Content may be a plain string, or a list of typed parts
    ({type:'text', text:...} / {type:'tool_result', ...} / image parts, etc.).
    We keep text verbatim (the whole point is inspecting exact words) and
    summarize non-text parts compactly so the payload stays sane.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                t = p.get("type")
                if t == "text" or "text" in p:
                    out.append(p.get("text") or "")
                elif t in ("image", "image_url", "input_image"):
                    out.append("[image]")
                elif t in ("tool_use", "tool_call"):
                    out.append(f"[tool_call {p.get('name','')}] {json.dumps(p.get('input') or p.get('arguments') or {}, default=str)}")
                elif t == "tool_result":
                    inner = p.get("content")
                    out.append("[tool_result] " + _normalize_content(inner))
                else:
                    out.append(json.dumps(p, ensure_ascii=False, default=str))
        return "\n".join(s for s in out if s)
    return json.dumps(content, ensure_ascii=False, default=str)


_COMPACTION_MARKERS = ("[CONTEXT COMPACTION]", "have been compacted")

# The live Honcho recall block is appended to the END of the CURRENT turn's user
# message (`...\n\n<memory-context>...</memory-context>`). It's injected fresh
# each turn and stripped once that message becomes a prior message, so the same
# user message changes bytes between turns. For cross-turn diffing we key the
# signature on the recall-STRIPPED text so a user turn keeps a stable identity
# (and doesn't read as 'new' just because its transient recall wrapper dropped).
# Display text is left untouched — the recall still renders where it's sent.
_RECALL_RE = re.compile(r"\s*<memory-context>.*?</memory-context>\s*$", re.S)


def _strip_recall(text):
    if not text:
        return text
    return _RECALL_RE.sub("", text)


def _msg_sig(role, text, tool_calls):
    """Stable per-message signature for cross-call diffing. Two messages with
    the same role + content + tool-call args are byte-identical in the payload,
    so the frontend can collapse them as 'replayed, unchanged'. A short hash
    keeps the wire payload small (we don't ship full text twice to compare it).
    """
    h = hashlib.sha1()
    h.update((role or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update((text or "").encode("utf-8", "replace"))
    for tc in (tool_calls or []):
        h.update(b"\x00")
        h.update((tc.get("name") or "").encode("utf-8", "replace"))
        h.update(b"\x00")
        h.update((tc.get("args_raw") or "").encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def _extract_tool_uses(m):
    """Return a message's tool CALLS as a uniform list of
    {call_id, name, args_raw} dicts, handling both wire formats:

      * OpenAI: top-level ``tool_calls`` = [{id, function:{name, arguments}}]
        (arguments is a JSON STRING).
      * Anthropic: ``content`` is a list with {type:'tool_use', id, name, input}
        blocks (input is a JSON OBJECT, so we re-serialize to a string to match
        the OpenAI ``arguments`` convention the rest of the code expects).

    Hermes currently snapshots its internal OpenAI-shaped ``api_messages`` (the
    Anthropic block conversion happens downstream in the adapter, after capture),
    so today every snapshot is the OpenAI shape. We handle the Anthropic shape
    too so Rotom stays correct if it's ever fed native-Anthropic traces (e.g. a
    future capture point, or an external collaborator's payloads)."""
    out = []
    tcs = m.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            out.append({
                "call_id": tc.get("id"),
                "name": fn.get("name", "") or "",
                "args_raw": fn.get("arguments", "") or "",
            })
        return out
    # Anthropic: tool_use blocks inside content.
    content = m.get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("tool_use", "tool_call"):
                inp = b.get("input")
                if inp is None:
                    inp = b.get("arguments")
                if isinstance(inp, str):
                    raw = inp
                elif inp is None:
                    raw = ""
                else:
                    raw = json.dumps(inp, ensure_ascii=False, default=str)
                out.append({
                    "call_id": b.get("id"),
                    "name": b.get("name", "") or "",
                    "args_raw": raw,
                })
    return out


def _extract_tool_results(m):
    """Return a message's tool RESULTS as a list of (call_id, result_text),
    handling both wire formats:

      * OpenAI: a whole message with role=='tool' and a top-level
        ``tool_call_id`` — the message content IS the result.
      * Anthropic: a role=='user' message whose ``content`` list carries
        {type:'tool_result', tool_use_id, content} blocks (one user message can
        bundle several results)."""
    role = m.get("role")
    if role == "tool":
        cid = m.get("tool_call_id")
        if cid:
            return [(cid, _normalize_content(m.get("content")))]
        return []
    content = m.get("content")
    results = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                cid = b.get("tool_use_id") or b.get("tool_call_id")
                if cid:
                    results.append((cid, _normalize_content(b.get("content"))))
    return results


def _effective_role(m):
    """Normalize an Anthropic tool-result message (role=='user' carrying ONLY
    tool_result blocks) to the logical role 'tool'.

    This is load-bearing for turn alignment: Rotom keys a turn's number on the
    count of user messages in its payload, and Anthropic delivers tool results
    as role=='user'. Without this, those results would be miscounted as user
    turns and shatter the turn numbering. OpenAI tool results are already
    role=='tool', so they're unaffected. A user message that mixes real text
    with tool_result blocks stays 'user' (it carries genuine user content)."""
    role = m.get("role")
    if role != "user":
        return role
    content = m.get("content")
    if not isinstance(content, list) or not content:
        return role
    saw_tool_result = False
    saw_other = False
    for b in content:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            saw_tool_result = True
        elif isinstance(b, dict) and b.get("type") in ("text",) and (b.get("text") or "").strip():
            saw_other = True
        elif isinstance(b, str) and b.strip():
            saw_other = True
        elif isinstance(b, dict) and b.get("type") not in ("tool_result", "text"):
            saw_other = True
    return "tool" if (saw_tool_result and not saw_other) else role


def _parse_assembled(assembled_json):
    """Parse the stored assembled_prompt JSON (the api_messages array as sent)
    into a list the frontend can render: one entry per message with role,
    normalized text, a char count, and STRUCTURED tool calls (so the TOOLS lane
    can pretty-print args per-key instead of dumping a flattened string). Each
    message also carries a `sig` for cross-call collapse and a `compacted` flag
    when the message is a context-compaction summary. Returns
    (messages[], total_chars) or (None, 0) if absent/unparseable.
    """
    if not assembled_json:
        return None, 0
    try:
        arr = json.loads(assembled_json)
    except Exception:
        return None, 0
    if not isinstance(arr, list):
        return None, 0
    msgs = []
    total = 0
    # First pass: map call_id -> result text, so an assistant's tool calls can
    # carry their paired result. Format-agnostic: OpenAI delivers results as a
    # role=='tool' message keyed by tool_call_id; Anthropic bundles them as
    # tool_result blocks inside a role=='user' message keyed by tool_use_id.
    # _extract_tool_results handles both and returns (call_id, text) pairs.
    results_by_id = {}
    for m in arr:
        if isinstance(m, dict):
            for cid, rtext in _extract_tool_results(m):
                results_by_id[cid] = rtext
    for m in arr:
        if not isinstance(m, dict):
            continue
        # Logical role — an Anthropic role=='user' message that carries ONLY
        # tool_result blocks is really a tool turn; normalize so user-message
        # counting (turn alignment) and the tool-stub UI treat it correctly.
        role = _effective_role(m)
        content_text = _normalize_content(m.get("content"))
        text = content_text
        # Tool calls this message makes, in EITHER wire format (OpenAI top-level
        # tool_calls, or Anthropic tool_use content blocks). Kept STRUCTURED so
        # the frontend can render args readably and weight the heavy ones (e.g.
        # a write_file `content` field). We also fold a flattened form into
        # `text` for the verbatim/back-compat view.
        tool_calls = []
        extra = []
        for tu in _extract_tool_uses(m):
            name = tu["name"]
            raw = tu["args_raw"]
            cid = tu["call_id"]
            tool_calls.append({
                "call_id": cid,
                "name": name,
                "args_raw": raw,
                "args_pretty": _pretty_args(name, raw),
                "args_fields": _arg_fields(raw),
                "chars": len(raw),
                # Paired result content, so the card can show args + result in
                # one box. None if the result isn't in this payload yet.
                "result": results_by_id.get(cid),
                "result_id": cid,
            })
            extra.append(f"[tool_call {name}] {raw}")
        if extra:
            text = (text + "\n" + "\n".join(extra)).strip() if text else "\n".join(extra)
        compacted = any(mark in (text or "") for mark in _COMPACTION_MARKERS)
        total += len(text)
        # The call id(s) this message ANSWERS (if any) — lets the frontend stub
        # the standalone result entry once it's shown inside the assistant card.
        # OpenAI: the single tool_call_id; Anthropic: the first tool_result id.
        answered = _extract_tool_results(m)
        answered_id = answered[0][0] if answered else None
        msgs.append({
            "role": role,
            "text": text,
            "content_text": content_text,
            "chars": len(text),
            "tool_call_id": answered_id,
            "tool_calls": tool_calls,
            # Diff signature ignores the transient Honcho recall block so a user
            # message keeps a stable identity across turns (it's stripped once
            # the message becomes prior context). Display text stays full.
            "sig": _msg_sig(role, _strip_recall(content_text), tool_calls),
            "compacted": compacted,
        })
    return msgs, total


def _shape_call(s):
    """Shape a single API-call snapshot for the frontend, or None.

    Each snapshot is one API call within a turn — its own assembled_prompt
    (the exact payload sent) plus the recall block that rode on it and the
    provider token stats for that call. Returns None only when the row carries
    neither a recall block nor an assembled prompt.
    """
    if not s:
        return None
    has_block = bool((s.get("honcho_block") or "").strip())
    assembled_msgs, assembled_chars = _parse_assembled(s.get("assembled_prompt"))
    has_assembled = bool(assembled_msgs)
    if not has_block and not has_assembled:
        return None
    return {
        "block": s.get("honcho_block"),
        "tokens": s.get("honcho_tokens"),
        "total_input_tokens": s.get("total_input_tokens"),
        "cache_read_tokens": s.get("cache_read_tokens"),
        "cache_write_tokens": s.get("cache_write_tokens"),
        "turn_id": s.get("turn_id"),
        "api_call_index": s.get("api_call_index"),
        "model": s.get("model"),
        # Full assembled prompt (the exact api_messages array as sent),
        # parsed to one entry per message. None when not captured.
        "assembled": assembled_msgs,
        "assembled_chars": assembled_chars,
    }


def _diff_calls(calls, prev_turn_sigs=None):
    """Tag each call's messages for the cached-collapse view.

    Within a turn, call K's payload is call K-1's payload plus whatever was
    appended (the new user message + recall on call 1; the tool result(s) that
    triggered the round-trip on call 2+). Walk the calls in order and, for each
    message, set `seen_in_prev` = its signature appeared in the immediately
    previous call's payload. The frontend collapses seen-in-prev messages
    ('replayed, unchanged') and expands the new ones ('new this call').

    `prev_turn_sigs` seeds the comparison for call-1 (ci==0) with the previous
    TURN's final-call signatures. Without it, call-1 has nothing to diff against
    and marks the entire replayed transcript 'new' — which is wrong whenever a
    turn carries prior conversation (i.e. every turn after the first). With it,
    call-1 correctly collapses the replayed transcript and surfaces only the
    genuinely new message(s) this turn added (the new user message + recall).

    Also sets per-call `compacted` — True only when the compaction summary is
    NEW this call (its sig wasn't in the previous call). A compaction happens
    once; after that the transcript-with-summary replays normally and should
    collapse like any other stable prefix. So we badge/force-open only the call
    where the rewrite actually lands, not every later call that still carries
    the (now-stable) summary message.
    """
    prev_sigs = set(prev_turn_sigs) if prev_turn_sigs else set()
    for ci, call in enumerate(calls):
        msgs = call.get("assembled") or []
        # A compaction summary is "new" iff it appears this call but its sig was
        # not in the previous call. That's the call where the prefix was rewritten.
        new_compaction = any(
            m.get("compacted") and m.get("sig") not in prev_sigs
            for m in msgs
        )
        for m in msgs:
            # Compare against the prior call's sigs — for ci==0 that's the
            # previous turn's final payload (seeded above), so the replayed
            # transcript collapses instead of being marked all-new.
            m["seen_in_prev"] = (bool(prev_sigs) and m.get("sig") in prev_sigs)
        # On the rewrite call, the prior block changed — don't pretend any of it
        # is "replayed unchanged"; surface it.
        if new_compaction:
            for m in msgs:
                m["seen_in_prev"] = False
        call["compacted"] = new_compaction
        # prev_index is the within-turn previous call (None for call-1, which
        # diffs against the prior turn, not a sibling call).
        call["prev_index"] = ci - 1 if ci > 0 else None
        prev_sigs = {m.get("sig") for m in msgs}
    return calls


def _call_user_count(call):
    """How many role=user messages are in this call's assembled payload.

    The number of user messages in a turn's FIRST API-call payload equals that
    turn's real ordinal (turn 1 carries 1 user msg, turn 3 carries 3, ...),
    because every prior user message is replayed in the transcript. We use this
    to align captured snapshots to the real user-message turns even when the
    leading turn(s) were never captured (trace started mid-session)."""
    if not call:
        return 0
    return sum(1 for m in (call.get("assembled") or []) if m.get("role") == "user")


def _shape_group(group, prev_turn_sigs):
    """Shape one snapshot group (a turn's API calls) for the UI and band it.

    `prev_turn_sigs` is the set of message signatures from the PREVIOUS turn's
    final call, so call-1 of this turn can collapse the replayed transcript
    instead of marking the whole prior conversation 'new' (the off-by-one that
    made an uncaptured leading turn look like its successor). Returns
    (calls[], first_call, last_call_sigs)."""
    calls = []
    for s in (group or []):
        shaped = _shape_call(s)
        if shaped:
            calls.append(shaped)
    _diff_calls(calls, prev_turn_sigs)
    first = calls[0] if calls else None
    last_sigs = set()
    if calls:
        last_sigs = {m.get("sig") for m in (calls[-1].get("assembled") or [])}
    return calls, first, last_sigs


def build_trace(session_id):
    meta = load_session_meta(session_id)
    if meta is None:
        return None
    messages = load_messages(session_id)
    raw_turns = parse_turns(messages)
    snapshots = load_prompt_snapshots(session_id)

    turns = []
    # Align captured snapshot groups to REAL user-message turns by ordinal, not
    # by parallel index. A snapshot group's real turn number = the count of user
    # messages in its first call's payload (every prior user msg is replayed, so
    # turn N's payload carries N user messages). When trace capture starts
    # mid-session, leading turns have no snapshot; parallel indexing would then
    # shift every captured group onto the wrong turn (turn 2's payload shown as
    # "Turn 1", etc.). Keying by user-count fixes that and lets us mark the
    # uncaptured leading turns explicitly.
    #
    # We shape lazily so each group can be banded against the PREVIOUS turn's
    # final-call signatures (cross-turn cached-collapse). Build a turn_number ->
    # raw group map first, then walk turns in order shaping as we go.
    groups_by_turn = {}
    for group in snapshots:
        if not group:
            continue
        # Peek the first call's user-message count without fully banding yet.
        probe = _shape_call(group[0])
        tnum = _call_user_count(probe)
        if tnum and tnum not in groups_by_turn:
            groups_by_turn[tnum] = group
    prev_turn_sigs = set()
    # Running record of every message rendered in PRIOR turns. By turn N, all
    # of this is still in the model's context window (the transcript is re-sent
    # each turn) — the per-turn view otherwise hides it, making each turn look
    # like the model only saw the system prompt + the current message.
    prior_msgs = []
    for turn_idx, t in enumerate(raw_turns):
        turn_number = turn_idx + 1   # 1-indexed real turn (one per user message)
        u = t["user"]
        # Snapshot the prior-history as it stood entering THIS turn.
        prior_for_turn = {
            "count": len(prior_msgs),
            "messages": list(prior_msgs),  # shallow copy — frozen at this turn
        }
        # Build an ordered step list that preserves real interleaving:
        #   assistant text  ->  tool call (with its result)  ->  more text ...
        steps = []
        pending_calls = {}   # call_id -> step index awaiting its result
        n_calls = 0
        final_text = None
        final_reason = None
        final_tokens = None

        for m in t["msgs"]:
            role = m.get("role")
            if role == "assistant":
                txt = m.get("content")
                reasoning = m.get("reasoning") or m.get("reasoning_content")
                if (txt and txt.strip()) or reasoning:
                    steps.append({
                        "kind": "assistant",
                        "content": txt or "",
                        "reasoning": reasoning,
                        "token_count": m.get("token_count"),
                        "finish_reason": m.get("finish_reason"),
                    })
                    if txt and txt.strip():
                        final_text = txt
                        final_reason = m.get("finish_reason")
                        final_tokens = m.get("token_count")
                for tc in _summarize_tool_calls(m):
                    n_calls += 1
                    idx = len(steps)
                    steps.append({
                        "kind": "tool_call",
                        "name": tc["name"],
                        "arguments": tc["arguments"],
                        "command": _pretty_args(tc["name"], tc["arguments"]),
                        "result": None,
                    })
                    if tc["call_id"]:
                        pending_calls[tc["call_id"]] = idx
            elif role == "tool":
                cid = m.get("tool_call_id")
                content = m.get("content")
                name = m.get("tool_name")
                if cid and cid in pending_calls:
                    steps[pending_calls[cid]]["result"] = content
                    if not steps[pending_calls[cid]].get("name"):
                        steps[pending_calls[cid]]["name"] = name
                    del pending_calls[cid]
                else:
                    # orphan result (no matching call captured) — show standalone
                    steps.append({
                        "kind": "tool_call", "name": name, "arguments": "",
                        "command": "", "result": content,
                    })

        group = groups_by_turn.get(turn_number)
        turn_calls, first_call, last_sigs = _shape_group(group, prev_turn_sigs)
        captured = bool(turn_calls)
        turns.append({
            "user": None if u is None else {
                "content": u.get("content"),
                "token_count": u.get("token_count"),
                "timestamp": u.get("timestamp"),
            },
            "steps": steps,
            # First call's recall — kept for the honcho lane + token rollup.
            "honcho": first_call,
            # Every API call in this turn, each with its own exact assembled
            # payload + recall + token stats. This is the per-call sub-stepper.
            "calls": turn_calls,
            # True when this turn has captured prompt snapshots. False = the
            # turn happened but trace capture wasn't running for it (typically
            # leading turns before capture started). The UI shows an explicit
            # "not captured" marker rather than silently shifting numbering.
            "captured": captured,
            "turn_number": turn_number,
            "prior": prior_for_turn,
            "summary": {
                "tool_calls": n_calls,
                "final_text": final_text,
                "final_reason": final_reason,
                "final_tokens": final_tokens,
            },
        })
        # Seed the next turn's call-1 banding with this turn's final payload, so
        # the replayed transcript collapses across the turn boundary. Only carry
        # it forward when this turn actually had a captured payload.
        if last_sigs:
            prev_turn_sigs = last_sigs

        # Fold THIS turn's messages into the running prior-history so the NEXT
        # turn can show "everything already in context." Compact previews only
        # (role + truncated text + tool name) to keep the payload light.
        if u is not None:
            prior_msgs.append(_prior_preview("user", u.get("content"), u.get("timestamp")))
        for m in t["msgs"]:
            role = m.get("role")
            if role == "assistant":
                txt = m.get("content") or ""
                tcs = _summarize_tool_calls(m)
                if txt.strip():
                    prior_msgs.append(_prior_preview("assistant", txt, m.get("timestamp")))
                for tc in tcs:
                    prior_msgs.append(_prior_preview(
                        "tool_call", _pretty_args(tc["name"], tc["arguments"]),
                        m.get("timestamp"), tool=tc["name"]))
            elif role == "tool":
                prior_msgs.append(_prior_preview(
                    "tool_result", m.get("content"), m.get("timestamp"),
                    tool=m.get("tool_name")))

    # Session-level Honcho recall aggregate for the cost bar: how much
    # memory-recall weight (in estimated tokens) was injected across the
    # captured turns, and how many turns actually carried a recall block.
    # snapshots is now a list of per-turn groups (each a list of API calls);
    # use the FIRST call per turn as that turn's representative recall (the
    # recall block is assembled once per turn and rides every call in it).
    _first_calls = [g[0] for g in snapshots if g]
    _hon_turns = [s for s in _first_calls if (s.get("honcho_block") or "").strip()]
    honcho_summary = {
        "captured": bool(_hon_turns),
        "turns": len(_hon_turns),
        "total_tokens": sum((s.get("honcho_tokens") or 0) for s in _hon_turns),
        "avg_tokens": (
            round(sum((s.get("honcho_tokens") or 0) for s in _hon_turns) / len(_hon_turns))
            if _hon_turns else 0
        ),
    }

    return {
        "session_id": session_id,
        "meta": {
            "title": meta.get("title"),
            "model": meta.get("model"),
            "platform": meta.get("source"),
            "started_at": meta.get("started_at"),
            "ended_at": meta.get("ended_at"),
            "message_count": meta.get("message_count"),
            "input_tokens": meta.get("input_tokens"),
            "output_tokens": meta.get("output_tokens"),
            "cache_read_tokens": meta.get("cache_read_tokens"),
            "cache_write_tokens": meta.get("cache_write_tokens"),
            "reasoning_tokens": meta.get("reasoning_tokens"),
            "api_call_count": meta.get("api_call_count"),
            "cost_usd": meta.get("estimated_cost_usd"),
            "actual_cost_usd": meta.get("actual_cost_usd"),
            "origin": _classify_origin(meta.get("source"), meta.get("parent_session_id")),
            "parent_session_id": meta.get("parent_session_id"),
            "parent_title": _lookup_title(meta.get("parent_session_id")),
            "honcho": honcho_summary,
        },
        "system_prompt": meta.get("system_prompt") or "",
        "turn_count": len(turns),
        "turns": turns,
    }


def read_token():
    try:
        return TV_TOKEN.read_text().strip()
    except Exception:
        return ""


def fetch_canonical_css():
    """Proxy TV's active-theme canonical stylesheet, with a short cache."""
    now = time.time()
    if _CANON_CACHE["body"] and (now - _CANON_CACHE["ts"] < _CANON_TTL):
        return _CANON_CACHE["body"]
    try:
        req = urllib.request.Request(f"{TV_BASE}/canonical/v1/styles.css")
        with urllib.request.urlopen(req, timeout=4) as r:
            body = r.read()
        _CANON_CACHE["body"] = body
        _CANON_CACHE["ts"] = now
        return body
    except Exception:
        return _CANON_CACHE["body"] or b"/* canonical css unavailable */"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/":
            try:
                html = (Path(__file__).parent / "public" / "index.html").read_bytes()
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._cors()
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/sessions":
            try:
                self._json({"sessions": load_sessions()})
            except Exception as e:
                self._json({"error": str(e), "sessions": []}, 500)
            return

        if path.startswith("/trace/"):
            sid = unquote(path[len("/trace/"):])
            try:
                trace = build_trace(sid)
                if trace is None:
                    self._json({"error": "session not found", "turns": []}, 404)
                else:
                    self._json(trace)
            except Exception as e:
                self._json({"error": str(e), "turns": []}, 500)
            return

        if path == "/token":
            self._json({"token": read_token()})
            return

        if path == "/canonical.css":
            body = fetch_canonical_css()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        # Proxy theme font files (Departure Mono etc.) — the canonical CSS
        # references them via absolute /themes/... paths that would otherwise
        # resolve against our origin and 404.
        if path.startswith("/themes/"):
            try:
                with urllib.request.urlopen(f"{TV_BASE}{path}", timeout=4) as r:
                    body = r.read()
                    ctype = r.headers.get("Content-Type", "font/woff2")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=86400")
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                self.send_response(404)
                self._cors()
                self.end_headers()
            return

        if path == "/health":
            self._json({"status": "ok", "port": PORT})
            return

        self.send_response(404)
        self._cors()
        self.end_headers()


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def run():
    print(f"Context Trace Viewer on http://{HOST}:{PORT}")
    print(f"Reading from {STATE_DB}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    run()
