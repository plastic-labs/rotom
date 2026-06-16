# Capturing the per-turn prompt + Honcho recall in Hermes

**Audience:** teams running their own Hermes agents who want to inspect exactly
what got sent to the model each turn — including the runtime-injected Honcho
recall block.
**Status:** implemented and live on the machine Rotom targets. Verified against
`~/.hermes/hermes-agent/` source and `~/.hermes/state.db`.

This is the Hermes-side companion to Rotom (the Context Trace Viewer). Rotom only
*reads*; this doc is the *writer* it depends on. Without these core changes,
Rotom lists sessions but has nothing to show in the per-turn context view.

---

## The problem

Every turn, Hermes assembles the full prompt — system prompt + history + a
runtime `<memory-context>` block from Honcho (Session Summary, User/AI
Representation, Peer Card, Deductive + Inductive observations) — sends it to the
model, and **throws the assembled string away**. Stock Hermes persists only the
*static* `sessions.system_prompt` (captured once at session start). So the
recalled, per-turn payload — the thing that actually shapes each response — is
invisible after the fact.

The fix persists, per API call, both the isolated Honcho block and the full
assembled prompt — write-only, out-of-band, behind a flag — so it can never
affect the running turn or break prompt caching.

---

## What was implemented

All in `~/.hermes/hermes-agent/`.

### 1. New `prompt_snapshots` table — `hermes_state.py`

Self-creates via `CREATE TABLE IF NOT EXISTS` on next start (no manual migration).
Exact current schema:

```sql
CREATE TABLE IF NOT EXISTS prompt_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    message_id INTEGER,
    turn_id TEXT,
    api_call_index INTEGER,        -- nth API call in the session
    created_at REAL NOT NULL,
    honcho_block TEXT,             -- the isolated <memory-context> payload, verbatim
    honcho_tokens INTEGER,         -- rough token weight of that block
    assembled_prompt TEXT,         -- the FULL api_messages array as sent (JSON)
    total_input_tokens INTEGER,    -- provider-reported input for this call
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    model TEXT
);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_session ON prompt_snapshots(session_id, id);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_message ON prompt_snapshots(message_id);
```

> **Note on `assembled_prompt`:** the very first cut of this captured only the
> isolated `honcho_block` to keep storage small. It was later widened to also
> store the full `api_messages` array (system + history + recall-injected user)
> as JSON, because the Honcho slice alone is an incomplete window — the full
> assembled string is what truly answers "what exact words went to the model this
> turn." Both are stored; `honcho_block` is the denormalized slice for the trend
> view. The full prompt is ~tens of KB per turn, so over a long session this adds
> up — it's flag-gated for that reason.

### 2. `save_prompt_snapshot()` — `hermes_state.py`

A plain `INSERT` into `prompt_snapshots`, called from the loop after the response
returns (so the provider's token/cache numbers are available to fill the columns).

### 3. Capture hook — `agent/conversation_loop.py`

Fires on the success path of each API call (it reads `canonical_usage`, which
only exists after a successful response). Current shape:

```python
# Both honcho_block and assembled_prompt are built at request time and
# discarded by stock Hermes. Gated off by default behind trace.capture_honcho.
# Fully isolated in its own guard so a capture failure can never break the turn,
# write-only / out-of-band so prompt caching is unaffected. Only writes when a
# recall block actually accompanied this call.
try:
    if _captured_honcho_block:
        from hermes_cli.config import load_config_readonly
        _cfg = load_config_readonly()
        _trace_cfg = _cfg.get("trace", {}) if isinstance(_cfg, dict) else {}
        if _trace_cfg.get("capture_honcho"):
            _assembled = None
            try:
                _assembled = json.dumps(api_messages, ensure_ascii=False, default=str)
            except Exception:
                _assembled = None
            agent._session_db.save_prompt_snapshot(
                session_id=agent.session_id,
                honcho_block=_captured_honcho_block,
                turn_id=turn_id,
                api_call_index=api_call_count,
                honcho_tokens=estimate_tokens_rough(_captured_honcho_block),
                assembled_prompt=_assembled,
                total_input_tokens=canonical_usage.input_tokens,
                cache_read_tokens=canonical_usage.cache_read_tokens,
                cache_write_tokens=canonical_usage.cache_write_tokens,
                model=agent.model,
            )
except Exception as e:
    logger.debug("Honcho prompt-snapshot capture failed (session=%s): %s",
                 agent.session_id, e)
```

`_captured_honcho_block` is set once in the outer loop alongside `api_messages`
(it reuses the block already built for injection — built once, not twice — so the
stored block is byte-identical to what was sent). The inner loop is just the
retry loop re-sending the same `api_messages`, so the pairing stays correct.

**The four properties that made this safe to land in Hermes core** (mirror these
in any Hermes contribution — they are the project's cardinal rules):

1. **Config flag, off by default** — `trace.capture_honcho` lives in
   `config.yaml` (read via `load_config_readonly()`). It's a behavioral flag,
   **not** a secret, so it does NOT belong in `.env`.
2. **Crash-isolated** — the whole block is inside its own `try`; a capture
   failure can never break the turn.
3. **Write-only / out-of-band** — it does not touch the assembled prompt or add
   a message, so **per-conversation prompt caching stays intact** (the single
   most important Hermes invariant — anything that mutates past context
   multiplies the user's cost).
4. **Captured only when a recall actually accompanied the call** — gated on
   `_captured_honcho_block` being non-empty, so no empty rows.

---

## How to enable it on your agents

1. **Be on a Hermes build with these changes.** The table self-creates
   (`CREATE TABLE IF NOT EXISTS`) on next start — nothing manual. The hook and
   `save_prompt_snapshot()` must be present in the source.
2. **Set the flag** in `config.yaml`:
   ```yaml
   trace:
     capture_honcho: true
   ```
3. **Restart the gateway / process.** Config + core-code changes only take
   effect on a fresh process; flipping the flag mid-session does **not**
   retroactively add the hook, and there is no backfill of past sessions.
4. **Read it back** from `~/.hermes/state.db`, **read-only** so you never block
   Hermes' writer (Hermes is the only writer):
   ```sql
   -- sqlite3 'file:/path/to/state.db?mode=ro'
   SELECT session_id, turn_id, honcho_tokens, total_input_tokens,
          cache_read_tokens, length(honcho_block) AS block_chars,
          length(assembled_prompt) AS prompt_chars
   FROM prompt_snapshots
   ORDER BY id DESC LIMIT 20;
   ```

---

## Honest caveats — read before sharing

- **Per-message true token counts are still NOT captured.**
  `messages.token_count` is `NULL` for every row. Any per-message token figure a
  viewer shows is a `chars/4` **estimate**, not provider truth. Mapping the
  provider's per-call usage back onto individual messages was scoped but never
  built. (The *session*-level and *snapshot*-level token columns —
  `total_input_tokens`, `cache_read_tokens`, etc. — ARE provider truth.)
- **Snapshots only accrue going forward.** Sessions that ran before the flag was
  on (or before the code loaded) have zero rows — no backfill.
- **`honcho_tokens` is a rough estimate** (`estimate_tokens_rough`), not the
  tokenizer-exact count.
- **Storage grows with `assembled_prompt`.** It's the full per-turn message array
  as JSON (tens of KB/turn). Flag-gated for that reason; if a long-running agent
  has it on permanently, plan for the DB growth or add a retention prune.

---

## Why this matters (the cost story)

In observed sessions here, **cache-read tokens are the dominant cost driver**
(one session climbed 4.59M → 7.88M cache-read across a few turns, $5.96 → $8.21)
— the static prefix being re-read every turn. The Honcho recall block rides on
top of that each turn. Capturing the exact per-turn prompt + the isolated Honcho
slice is the first step to attributing and trimming context cost instead of
guessing. That's the whole point.

---

## Files (on the machine this was built on)

```
~/.hermes/hermes-agent/hermes_state.py             # prompt_snapshots schema + save_prompt_snapshot()
~/.hermes/hermes-agent/agent/conversation_loop.py  # the gated capture hook
~/.hermes/hermes-agent/hermes_cli/config.py        # trace.* config surface
~/.hermes/state.db                                 # prompt_snapshots table lives here
```

The companion viewer ("Rotom" / Context Trace Viewer) that renders these
snapshots is in this repo — see `README.md`. Rotom surfaces both the isolated
`honcho_block` (the recall lane) and the full `assembled_prompt` (a "Full
assembled prompt" lane showing the exact `api_messages` array, one collapsible
entry per message).
