# Capturing the per-turn prompt + Honcho recall in Hermes

**Audience:** any developer who wants to inspect exactly what their Hermes agent
sends to the model each turn — including the runtime-injected Honcho recall
block.
**Status:** implemented and verified against `~/.hermes/hermes-agent/` source
and `~/.hermes/state.db`.

This is the Hermes-side companion to Rotom (the Context Trace Viewer). Rotom
only *reads*; this doc is the *writer* it depends on. Without these changes,
Rotom lists sessions but has nothing to show in the per-turn context
view.

---

## The problem

Every turn, Hermes assembles the full prompt — system prompt + history + a
runtime `<memory-context>` block from Honcho (Session Summary, User/AI
Representation, Peer Card, Deductive + Inductive observations) — sends it to
the model, and **throws the assembled string away**. Stock Hermes persists
only the *static* `sessions.system_prompt` (captured once at session start).
So the recalled, per-turn payload — the thing that actually shapes each
response — is invisible after the fact.

The fix persists, per API call, both the isolated Honcho block and the full
assembled prompt — write-only, out-of-band, behind a flag — so it can never
affect the running turn or break prompt caching.

---

## The plugin approach (survives `hermes update`)

Manual core-file patches to `conversation_loop.py` and `hermes_state.py` get
clobbered every time `hermes update` does a git pull on the hermes-agent repo.
The fix that survives updates is a **user plugin** in
`~/.hermes/plugins/rotom-capture/`, which lives entirely outside the repo and
is never touched by updates.

Hermes exposes two lifecycle hooks that make this possible:

- **`pre_api_request`** — fires before the API call. Receives
  `request_messages` (the full assembled message array), plus
  `api_request_id`, `turn_id`, `session_id`, `api_call_count`, `model`.
- **`post_api_request`** — fires after the response. Receives
  `api_request_id`, `turn_id`, `session_id`, `api_call_count`, `model`, and
  `usage` (a dict with `input_tokens`, `output_tokens`, `cache_read_tokens`,
  `cache_write_tokens`, `reasoning_tokens`, `total_tokens`).

The plugin correlates the two calls by `api_request_id`: stash the assembled
prompt + extracted Honcho block in `pre_api_request`, then write to
`prompt_snapshots` in `post_api_request` when usage is available.

### Plugin structure

```
~/.hermes/plugins/rotom-capture/
  plugin.yaml    # name, version, hooks: [pre_api_request, post_api_request]
  __init__.py    # register(ctx) → ctx.register_hook(...)
```

### What the plugin does

1. **`_ensure_schema()`** — runs `CREATE TABLE IF NOT EXISTS prompt_snapshots`
   against `~/.hermes/state.db` on plugin load. Self-managed; no dependency on
   `SCHEMA_SQL` in `hermes_state.py`.

2. **`_capture_enabled()`** — reads `trace.capture_honcho` from config (same
   flag as the old core-patch approach). Returns early if disabled.

3. **`_extract_honcho_block(request_messages)`** — scans the assembled messages
   array for a `<memory-context>...</memory-context>` tag and returns the inner
   content. The hook doesn't have direct access to `_ext_prefetch_cache`, but the
   block is injected into the user message content, so it's recoverable from
   `request_messages`.

4. **`_pre_api_request(**kwargs)`** — serializes `request_messages` to JSON,
   extracts the Honcho block, stashes both in a `_pending` dict keyed by
   `api_request_id`.

5. **`_post_api_request(**kwargs)`** — pops the pending entry, reads
   `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `model`, and
   `total_tokens` from the hook kwargs/usage dict, writes the row to
   `prompt_snapshots`.

### Enabling the plugin

1. Add `rotom-capture` to `plugins.enabled` in `~/.hermes/config.yaml`:
   ```yaml
   plugins:
     enabled:
       - rotom-capture
   ```

2. Ensure `trace.capture_honcho: true` is set in config:
   ```yaml
   trace:
     capture_honcho: true
   ```

3. Restart the gateway: `hermes gateway restart` (plugins are discovered at
   startup).

---

## Schema

The plugin's `_ensure_schema()` creates this table on load:

```sql
CREATE TABLE IF NOT EXISTS prompt_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    api_call_index INTEGER NOT NULL,
    created_at REAL NOT NULL,
    honcho_block TEXT,             -- the isolated <memory-context> payload, extracted from request_messages
    assembled_prompt TEXT,         -- the FULL request_messages array as sent (JSON)
    honcho_tokens INTEGER,         -- rough token weight of that block (chars/4 estimate)
    total_input_tokens INTEGER,    -- provider-reported input for this call
    cache_read_tokens INTEGER,     -- provider-reported cache-read tokens
    cache_write_tokens INTEGER,    -- provider-reported cache-write tokens
    model TEXT,                    -- model slug for this API call
    total_tokens INTEGER            -- provider-reported total tokens
);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_session ON prompt_snapshots(session_id, id);
CREATE INDEX IF NOT EXISTS idx_prompt_snapshots_created ON prompt_snapshots(created_at DESC);
```

> **Note on `assembled_prompt`:** the very first cut of this captured only the
> isolated `honcho_block` to keep storage small. It was later widened to also
> store the full `request_messages` array (system + history + recall-injected
> user) as JSON, because the Honcho slice alone is an incomplete window — the
> full assembled string is what truly answers "what exact words went to the
> model this turn." Both are stored; `honcho_block` is the denormalized slice
> for the trend view. The full prompt is ~tens of KB per turn, so over a long
> session this adds up — it's flag-gated for that reason.

> **Differences from the original core-patch approach:** the plugin extracts
> the Honcho block from `request_messages` (the assembled payload) rather than
> capturing it at injection time from `_ext_prefetch_cache`. This is slightly
> less precise but captures the same injected content — the block is
> byte-identical in `request_messages` to what was assembled. The plugin also
> writes directly to `state.db` via its own `sqlite3.connect()` rather than
> going through `agent._session_db`, which is fine because the write is
> out-of-band and the table is append-only.

---

## Safety properties

These are the cardinal rules for any capture feature in Hermes (from
`AGENTS.md`), and the plugin respects all of them:

1. **Config flag, off by default** — `trace.capture_honcho` lives in
   `config.yaml` (read via `load_config_readonly()`). It's a behavioral flag,
   **not** a secret, so it does NOT belong in `.env`.
2. **Crash-isolated** — the capture logic is inside its own `try/except`; a
   capture failure can never break the turn.
3. **Write-only / out-of-band** — it does not touch the assembled prompt or
   add a message, so **per-conversation prompt caching stays intact** (the
   single most important Hermes invariant — anything that mutates past
   context multiplies the user's cost).
4. **Only writes when a recall actually accompanied the call** — gated on
   the extracted Honcho block being non-empty, so no empty rows.

---

## How to enable it

1. **Install the plugin** at `~/.hermes/plugins/rotom-capture/` (see plugin
   structure above). The table self-creates on plugin load — nothing manual.
2. **Add it to `plugins.enabled`** in `config.yaml`:
   ```yaml
   plugins:
     enabled:
       - rotom-capture
   ```
3. **Set the flag** in `config.yaml`:
   ```yaml
   trace:
     capture_honcho: true
   ```
4. **Restart the Hermes process.** Plugins are discovered at startup; a
   running gateway won't pick up a new plugin until restarted. There is no
   backfill of past sessions.
5. **Read it back** from `~/.hermes/state.db`, **read-only** so you never
   block Hermes' writer:
   ```sql
   -- sqlite3 'file:/path/to/state.db?mode=ro'
   SELECT session_id, turn_id, honcho_tokens, total_input_tokens,
          cache_read_tokens, length(honcho_block) AS block_chars,
          length(assembled_prompt) AS prompt_chars
   FROM prompt_snapshots
   ORDER BY id DESC LIMIT 20;
   ```

---

## Caveats

- **Per-message true token counts are still NOT captured.**
  `messages.token_count` is `NULL` for every row. Any per-message token figure
  a viewer shows is a `chars/4` **estimate**, not provider truth. Mapping the
  provider's per-call usage back onto individual messages was scoped but never
  built. (The *session*-level and *snapshot*-level token columns —
  `total_input_tokens`, `cache_read_tokens`, etc. — ARE provider truth.)
- **Snapshots only accrue going forward.** Sessions that ran before the flag
  was on (or before the plugin loaded) have zero rows — no backfill.
- **`honcho_tokens` is a rough estimate** (`len(block) // 4`), not the
  tokenizer-exact count.
- **Storage grows with `assembled_prompt`.** It's the full per-turn message
  array as JSON (tens of KB/turn). Flag-gated for that reason; if a
  long-running agent has it on permanently, plan for the DB growth or add a
  retention prune.
- **Plugin extracts the Honcho block from `request_messages`** rather than
  capturing it at injection time. The block is byte-identical in the assembled
  payload, but if Hermes ever changes how the `<memory-context>` tag is
  injected (wrapping, escaping, nesting), the extractor may need updating.

---

## Why this matters (the cost story)

In observed sessions, **cache-read tokens are the dominant cost driver** (one
session climbed 4.59M → 7.88M cache-read across a few turns, $5.96 → $8.21) —
the static prefix being re-read every turn. The Honcho recall block rides on
top of that each turn. Capturing the exact per-turn prompt + the isolated
Honcho slice is the first step to attributing and trimming context cost
instead of guessing. That's the whole point.

---

## Files

```
~/.hermes/plugins/rotom-capture/plugin.yaml    # plugin manifest (hooks, name, version)
~/.hermes/plugins/rotom-capture/__init__.py    # register(), hooks, schema, extraction logic
~/.hermes/state.db                             # prompt_snapshots table lives here
```

The companion viewer ("Rotom" / Context Trace Viewer) that renders these
snapshots is in this repo — see `README.md`. Rotom surfaces both the isolated
`honcho_block` (the recall lane) and the full `assembled_prompt` (a "Full
assembled prompt" lane showing the exact `request_messages` array, one
collapsible entry per message).
