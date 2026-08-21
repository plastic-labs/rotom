"""Harness adapters for Rotom.

A harness is a module with:

    ID, LABEL, COLOR          shown in the sidebar filter / badge
    PREFIX                    session-id prefix ('' for unprefixed, e.g. Hermes)
    PROMPT_MARKERS            [(section_name, needle_or_list), ...] for the
                              system-prompt split
    available() -> bool
    list_sessions(limit) -> list[dict]     each dict MUST include harness=ID
    load_trace_parts(session_id)
        -> (session_id, meta, messages, snapshots, system_prompt) | None

To add a third harness: drop `harnesses/<name>.py` with those attributes and
append it to HARNESSES below. That's the whole registration. Don't invent a
plugin loader.

Session ids: prefixed harnesses (`openclaw:<uuid>`) are routed by PREFIX.
Unprefixed ids (Hermes) are tried only after no prefix matches, so a future
`codex:` store cannot collide with a Hermes row.
"""

from . import claude_code, hermes, openclaw

HARNESSES = [hermes, openclaw, claude_code]


def catalog():
    """Harnesses the UI can filter on. Always listed so a missing store still
    shows as a filter (empty), not as a vanished button."""
    return [
        {
            "id": h.ID,
            "label": h.LABEL,
            "color": h.COLOR,
            "available": bool(h.available()),
        }
        for h in HARNESSES
    ]


def list_all_sessions(limit=150):
    """Merge every harness. One store failing does not take the others down."""
    out = []
    for h in HARNESSES:
        try:
            out.extend(h.list_sessions(limit=limit) or [])
        except FileNotFoundError:
            continue
        except Exception:
            continue
    out.sort(key=lambda s: s.get("started_at") or 0, reverse=True)
    return out


def load_trace_parts(session_id):
    if not session_id:
        return None
    prefixed = [h for h in HARNESSES if getattr(h, "PREFIX", "")]
    unprefixed = [h for h in HARNESSES if not getattr(h, "PREFIX", "")]
    for h in prefixed:
        if session_id.startswith(h.PREFIX):
            try:
                return h.load_trace_parts(session_id)
            except Exception:
                return None
    for h in unprefixed:
        try:
            parts = h.load_trace_parts(session_id)
        except Exception:
            continue
        if parts:
            return parts
    return None


def harness_for(session_id):
    for h in HARNESSES:
        prefix = getattr(h, "PREFIX", "")
        if prefix and session_id.startswith(prefix):
            return h
    for h in HARNESSES:
        if not getattr(h, "PREFIX", ""):
            return h
    return None


def split_prompt(text, markers, head="System"):
    """Cut a compiled system prompt into named sections by substring needles.

    `markers` is [(name, needle)| (name, [needle, ...]), ...]. First hit wins
    per name; sections are ordered by appearance. Unknown prompts (no hits)
    come back as a single `head` section so the UI always has something to
    render.
    """
    if not text:
        return []
    cuts = [(head, 0)]
    for name, needles in markers or []:
        if isinstance(needles, str):
            needles = [needles]
        idx = None
        for n in needles:
            if not n:
                continue
            i = text.find(n)
            if i >= 0 and (idx is None or i < idx):
                idx = i
        if idx is not None:
            cuts.append((name, idx))
    cuts.sort(key=lambda c: (c[1], c[0]))
    seen = set()
    ordered = []
    for name, idx in cuts:
        if idx in seen:
            continue
        seen.add(idx)
        ordered.append((name, idx))
    out = []
    for i, (name, idx) in enumerate(ordered):
        end = ordered[i + 1][1] if i + 1 < len(ordered) else len(text)
        chunk = text[idx:end].strip()
        if chunk:
            out.append({"name": name, "text": chunk})
    return out or [{"name": head, "text": text}]
