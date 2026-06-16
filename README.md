# Rotom (Context Trace Viewer)

A small web app that lets you page through [Hermes
Agent](https://hermes-agent.nousresearch.com/docs) conversation sessions **turn
by turn** and inspect exactly what goes into the model's context window — the
full assembled system prompt, the user message, and every tool call paired with
its result, all in true execution order.

It's a single stdlib Python server plus one HTML file. No dependencies, no build
step, no framework.

---

## Quick start

> **Heads up — this may need Hermes-side changes.** Rotom reads columns that a
> vanilla Hermes install does not necessarily write. In particular it depends on
> a `system_prompt` column on the `sessions` table (the full assembled context
> per session) — that's the entire point of the tool. It's present and populated
> on the machine Rotom was built for, but you should confirm it exists on your
> own `state.db` rather than assume it. See
> [Hermes-side requirements](#hermes-side-requirements) below before expecting
> the trace view to work. The session *list* will populate from most DBs; the
> per-turn *context view* will be thin or empty without that column.

**Prerequisite:** [Hermes Agent](https://hermes-agent.nousresearch.com/docs)
installed and used at least once, so that `~/.hermes/state.db` exists with some
sessions in it — **plus** the schema additions described below. The viewer reads
that database; it does not generate data of its own.

```bash
git clone git@github.com:vintrocode/rotom.git
cd rotom
python3 server.py
```

Then open **http://localhost:32850/** in any browser. That's it — no other
process is required.

You should see your recent sessions in the left sidebar. Pick one and use `←` /
`→` to page through its turns.

---

## Hermes-side requirements

Rotom is a *reader* over Hermes' SQLite store. It cannot show data Hermes never
wrote. Concretely, it queries:

- **`sessions`** — `id`, `source`, `model`, `title`, `started_at`, `ended_at`,
  `message_count`, `parent_session_id`, cost columns, and crucially
  **`system_prompt`** (the assembled context for the session).
- **`messages`** — `role`, `content`, `tool_calls`, `tool_call_id`, `tool_name`,
  `timestamp`, `token_count`, `finish_reason`, `reasoning_content`.
- **`prompt_snapshots`** *(optional)* — per-API-call Honcho/context snapshots.
  Rotom checks for this table and skips it cleanly if absent.

The parts a **stock Hermes may not write**, and which therefore require a local
Hermes change to populate:

1. **`sessions.system_prompt`** — the full assembled system prompt per session.
   This is the headline feature; without it the context view is empty. On the
   machine Rotom was built for, this column is present and populated (424 of 428
   sessions at last check). Whether a clean Hermes install writes it depends on
   the Hermes version and config — confirm it on your own DB before assuming.
   If it's empty, you'll need a Hermes that persists the rendered prompt to this
   column.
2. **`messages.tool_calls` / `tool_call_id` pairing** — needed to render tool
   calls *with their arguments*, in execution order. If your Hermes stores tool
   calls differently (or only stores results), steps will look bare.
3. **`prompt_snapshots`** — only needed for the Honcho recall view; safe to skip.

**Bottom line for sharing:** your friend will need the same Hermes-side patch
you're running, or at minimum a Hermes that writes `sessions.system_prompt` and
preserves per-message `tool_calls`. Without it, Rotom runs and lists sessions
but the per-turn context view won't have the data it's designed to show. If the
schema differs, the safe path is to either port the same writer change into
their Hermes or adapt the `SELECT`s in `server.py` to whatever their schema
actually exposes.

---

### Configuration (all optional)

The defaults work out of the box. Override with environment variables if you
need to:

| Var        | Default                          | What it does                          |
|------------|----------------------------------|---------------------------------------|
| `PORT`     | `32850`                          | Listen port                           |
| `HOST`     | `0.0.0.0`                        | Bind address                          |
| `STATE_DB` | `~/.hermes/state.db`             | Path to your Hermes state DB          |
| `TV_BASE`  | `http://127.0.0.1:32848`         | Television base URL, for theming only |
| `TV_TOKEN` | `~/.television/state/token`      | TV bearer token file, for share links |

Example — a different port and an explicit DB path:

```bash
PORT=8080 STATE_DB=/home/me/.hermes/state.db python3 server.py
# open http://localhost:8080/
```

### Theming is optional

Rotom can pull live theme tokens (colors + fonts) from a running
[Television](https://github.com/) instance at `TV_BASE`, which is how it matches
the rest of that dashboard. **You do not need Television.** If nothing is
running at `TV_BASE`, the page falls back to its own built-in dark theme and
everything else works exactly the same. There's also a local light/dark toggle
(top right) that persists in `localStorage`.

---

## What it shows

For any session you pick from the sidebar:

- **System Prompt** — the actual assembled context the model received
  (typically tens of thousands of characters), auto-split into its real
  sub-sections (Persona, Memory, User Profile, Honcho context, Available Skills,
  Session Context). This is the ground truth for "what's in my context window,"
  not a reconstruction.
- **User Message** — the turn's user input, with token count.
- **Ordered steps** — assistant text and tool calls **interleaved exactly as
  they executed**. Each tool call shows:
  - `→ call` — the actual command / query / path / code (pulled from the call's
    arguments), not just the bare tool name.
  - `← result` — the output that call produced, paired via `tool_call_id`.

Sessions can be **pinned** (the pin icon on each row) to float them to the top
of the list. Pins are a local UI preference stored in `localStorage` — the
backend is read-only and never writes to your DB.

Keyboard: `←` / `→` page between turns.

---

## Architecture

```
  browser ──loads──> http://localhost:32850/   (this app)
                              │
                server.py (stdlib HTTPServer, threaded)
                              │
              ┌───────────────┴────────────────┐
        reads state.db                  (optional) proxies a
        ~/.hermes/state.db              Television theme stylesheet
        sessions + messages             + fonts from TV_BASE
```

- **`server.py`** — stdlib `http.server` (no deps), threaded, binds `HOST:PORT`.
- **`public/index.html`** — single-file vanilla-JS frontend, all paths relative.

### Data source

The viewer reads the **live SQLite store at `~/.hermes/state.db`**
(`sessions` + `messages` tables), opened **read-only** so it never blocks
Hermes' writer. It does *not* read the legacy `~/.hermes/sessions/*.jsonl`
files — Hermes stopped writing those in May 2026; everything since lives in
`state.db` (the same store `session_search` uses), including the stored
`system_prompt` column that powers the context view.

### Endpoints

| Route                | Returns                                                     |
|----------------------|-------------------------------------------------------------|
| `GET /`              | the viewer HTML                                             |
| `GET /sessions`      | 150 most recent sessions (id, title, model, tokens, times) |
| `GET /trace/<id>`    | `{ meta, system_prompt, turn_count, turns[] }`             |
| `GET /canonical.css` | proxies the TV active-theme stylesheet (optional)          |
| `GET /themes/*`      | proxies TV theme font files (optional)                     |
| `GET /token`         | TV bearer token (used only for share links)                |
| `GET /health`        | `{ "status": "ok", "port": <PORT> }`                       |

### Turn parsing

`parse_turns()` groups messages into turns (one user message + everything until
the next user message). `build_trace()` walks each turn's messages **in order**
and emits a `steps[]` array, pairing every tool result to its originating call
via `tool_call_id`. That's what makes tool calls render in real execution order
with the command inline, instead of collapsing a turn to its final text and a
flat bucket of orphaned results.

---

## Running it as a long-lived service

`server.py` is just a foreground process. For a clean clone, `python3
server.py` (or a process manager of your choice) is all you need.

If you want it to survive reboots and self-heal, a tiny watchdog cron works
well. The reference one used on the original deployment lives at
`~/.hermes/scripts/ctx_trace_watchdog.sh` and runs every 5 minutes:

- Healthy (`/health` → 200): exits silently.
- Down: kills any stale process **by listening port** (`ss -tlnp` → pid — the
  process argv is just `python3 server.py`, so `pkill -f` on the path does NOT
  match it), relaunches detached, polls health, prints one line only if it had
  to restart.

Force a fresh start (e.g. after a code change):

```bash
PORT=32850
PIDS=$(ss -tlnpH "sport = :$PORT" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)
[ -n "$PIDS" ] && kill -9 $PIDS
cd /path/to/rotom && nohup python3 server.py >/tmp/ctx-trace.log 2>&1 & disown
```

Verify:

```bash
curl -s http://127.0.0.1:32850/health           # {"status":"ok","port":32850}
curl -s -o /dev/null -w "%{http_code}\n" \
     http://127.0.0.1:32850/                     # 200
```

---

## Appendix: how it runs on the original (Vince's) droplet

This is the specific deployment Rotom was built for. None of it is required to
run the app yourself — it's here as a worked example.

- Lives on a Tailscale droplet, reachable tailnet-only at
  `http://100.108.173.72:32850/` (resolves from any device on the tailnet, not
  off it).
- Registered as a **Television URL artifact** on the **Interfaces** screen
  (artifact ID `01KTWAQAFSMB0JH7PTJ57W6E3G`), so it themes to whatever `tv
  set-theme` is set to. Departure Mono headings, Roboto Mono body.
- Kept alive by the watchdog cron described above (job name "Context Trace
  Viewer watchdog").

Gotchas specific to that setup:

- TV URL artifacts render live **only in the TV Electron client** — browser TV
  clients show a placeholder. (The app itself works in any browser at its own
  `:32850`; this only affects viewing it *inside* TV.)
- TV's `/artifact/<id>/` route 404s for URL artifacts (TV doesn't proxy the
  remote page), which is why the copy-link button copies `http://<host>:32850/`
  directly.
- The cloud `browser_*` tools time out booting the page (a Browserbase quirk);
  verify with `curl`, not a screenshot.
- Logs: `/tmp/ctx-trace.log`.

---

## Files

```
rotom/
├── server.py            # stdlib backend (state.db reader + optional theme proxy)
├── public/index.html    # vanilla-JS frontend
└── README.md            # this file
```
