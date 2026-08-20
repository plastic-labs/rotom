"""Hermes adapter — reads ~/.hermes/state.db (SQLite, read-only).

Session ids are unprefixed (historical deep links). PREFIX is ''.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

ID = "hermes"
LABEL = "Hermes"
COLOR = "#8ab4f8"
PREFIX = ""

PROMPT_MARKERS = [
    ("Memory (personal notes)", "MEMORY (your personal notes)"),
    ("User Profile", "USER PROFILE (who the user is)"),
    ("Honcho Memory / Context", ["# Honcho Memory", "<memory-context>"]),
    ("Available Skills", "<available_skills>"),
    ("Session Context", ["## Current Session Context", "Host: "]),
]

HERMES_HOME = Path.home() / ".hermes"
STATE_DB = Path(os.environ.get("STATE_DB", HERMES_HOME / "state.db"))


def available():
    return STATE_DB.exists()


def _connect():
    if not STATE_DB.exists():
        raise FileNotFoundError(
            f"Hermes state DB not found at {STATE_DB}. Install Hermes Agent and "
            f"run at least one session, or set STATE_DB to point at your state.db."
        )
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _query(fn):
    con = _connect()
    try:
        return fn(con)
    finally:
        con.close()


def _classify_origin(source, parent_session_id):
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
    if not session_id:
        return None

    def go(con):
        r = con.execute(
            "SELECT title FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return r["title"] if r else None

    try:
        return _query(go)
    except Exception:
        return None


def list_sessions(limit=150):
    def go(con):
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
                "harness": ID,
            })
        return out

    return _query(go)


def _load_session_meta(session_id):
    def go(con):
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
        return dict(r) if r else None

    return _query(go)


def _load_messages(session_id):
    def go(con):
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

    return _query(go)


def _load_prompt_snapshots(session_id):
    def go(con):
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
        for key in groups:
            groups[key].sort(key=lambda d: (
                d.get("api_call_index") if d.get("api_call_index") is not None else 0,
                d.get("id") or 0,
            ))
        return [groups[k] for k in order]

    return _query(go)


def load_trace_parts(session_id):
    meta = _load_session_meta(session_id)
    if meta is None:
        return None
    meta = dict(meta)
    meta["harness"] = ID
    meta["origin"] = _classify_origin(meta.get("source"), meta.get("parent_session_id"))
    meta["parent_title"] = _lookup_title(meta.get("parent_session_id"))
    messages = _load_messages(session_id)
    snapshots = _load_prompt_snapshots(session_id)
    return session_id, meta, messages, snapshots, meta.get("system_prompt") or ""
