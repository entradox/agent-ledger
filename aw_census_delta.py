"""Movement between Agent Watch census snapshots — what the paid census sells (D-4252).

The free ``GET /api/agent-watch/census`` is a stateless proxy: five totals, true
for one instant, gone the next. The paid route sells the one thing a stateless
proxy structurally cannot — the movement between snapshots:

    added[]      endpoints absent from the previous snapshot
    died[]       endpoints that went dead since the previous snapshot, or left
                 the registry altogether
    dead[]       the upstream dead list with registry names (upstream caps it)
    last_seen{}  every endpoint we have seen, with when and in what state

There is deliberately no ``since`` cursor: the caller remembers nothing and the
free route's contract stays untouched. The stored snapshot is this service's own
history; every paid call reads it, diffs against it, and replaces it.

Why only two per-endpoint states: upstream ``/v1/census`` splits alive from
unknown, but the per-endpoint feeds expose only which endpoints exist
(``/v1/endpoints``) and which are dead (``/v1/alerts``). So a per-endpoint state
here is ``dead`` (on the upstream dead list) or ``not_dead`` (present and not
proven dead). The dead list is truncated by upstream at ``DEAD_LIST_CAP``
entries; the payload reports that as ``coverage.dead_list_truncated``, and a
transition outside the window is never claimed.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

LOG = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
SNAPSHOT_NAME = "aw_census_snapshot.json"
DEAD_LIST_CAP = 500      # upstream /v1/alerts truncates its dead list here
LAST_SEEN_CAP = 20_000   # payload guard; the registry is ~7.5k endpoints
STATE_DEAD = "dead"
STATE_NOT_DEAD = "not_dead"

_LOCK = threading.Lock()


def utc_now() -> str:
    """Second-resolution UTC stamp, the format the upstream census uses."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def snapshot_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / SNAPSHOT_NAME


def _empty_snapshot() -> dict:
    return {"version": SNAPSHOT_VERSION, "ts": None, "seen": {}}


def load_snapshot(path: Path) -> dict:
    """Read the stored snapshot. A missing or corrupt file is an empty history.

    Corrupt is not fatal on purpose: the paid call can still answer the totals
    and start a fresh history. It is logged, never swallowed silently.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_snapshot()
    except (OSError, ValueError) as exc:
        LOG.warning("census snapshot unreadable at %s (%s) — starting a new "
                    "history", path, exc)
        return _empty_snapshot()
    if not isinstance(raw, dict) or not isinstance(raw.get("seen"), dict):
        LOG.warning("census snapshot at %s has an unexpected shape — starting a "
                    "new history", path)
        return _empty_snapshot()
    return {"version": SNAPSHOT_VERSION, "ts": raw.get("ts"), "seen": raw["seen"]}


def save_snapshot(path: Path, snapshot: dict) -> None:
    """Write the snapshot atomically — a reader never sees a half-written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _dead_map(dead_pairs) -> dict:
    """Normalize the upstream dead list (``[[url, name], ...]``) into a map.

    Rows that are not a URL pair are counted and logged rather than dropped
    silently — a shape change upstream must leave a trace.
    """
    out: dict = {}
    skipped = 0
    for item in dead_pairs or []:
        if isinstance(item, (list, tuple)) and item:
            url, name = item[0], (item[1] if len(item) > 1 else None)
        elif isinstance(item, dict):
            url, name = item.get("url"), item.get("name")
        else:
            url, name = None, None
        if not isinstance(url, str) or not url:
            skipped += 1
            continue
        out[url] = name if isinstance(name, str) else None
    if skipped:
        LOG.warning("upstream dead list had %d row(s) that are not [url, name]",
                    skipped)
    return out


def _current_states(urls, dead: dict) -> dict:
    """Map each endpoint in the registry to its state for this snapshot."""
    current: dict = {}
    for url in urls or []:
        if not isinstance(url, str) or not url:
            continue
        current[url] = STATE_DEAD if url in dead else STATE_NOT_DEAD
    return current


def _diff(prior_seen: dict, current: dict, now: str):
    """Return (added, died) against the previous snapshot."""
    prior_members = {u for u, v in prior_seen.items()
                     if isinstance(v, dict) and v.get("present")}
    added = [{"url": u, "first_seen": now}
             for u in sorted(current) if u not in prior_members]
    died = []
    for url in sorted(prior_members):
        prior_state = (prior_seen.get(url) or {}).get("state")
        prior_at = (prior_seen.get(url) or {}).get("at")
        if url not in current:
            died.append({"url": url, "reason": "gone", "last_seen": prior_at})
        elif current[url] == STATE_DEAD and prior_state != STATE_DEAD:
            died.append({"url": url, "reason": "went_dead", "last_seen": prior_at})
    return added, died


def record(path: str | Path, *, urls, dead_pairs, dead_total=None,
           now: str | None = None) -> dict:
    """Diff the current census against the stored snapshot, store, and answer.

    `urls` is the registry membership (upstream /v1/endpoints), `dead_pairs` the
    upstream dead list, `dead_total` the census's own dead count (so the payload
    can say how much of the dead list the cap hid).
    """
    now = now or utc_now()
    dead = _dead_map(dead_pairs)
    current = _current_states(urls, dead)
    path = Path(path)

    with _LOCK:
        prior = load_snapshot(path)
        prior_seen = prior["seen"]
        added, died = _diff(prior_seen, current, now)

        seen: dict = {}
        for url, v in prior_seen.items():
            if isinstance(v, dict):
                seen[url] = {"at": v.get("at"), "state": v.get("state"),
                             "present": False}
        for url, state in current.items():
            seen[url] = {"at": now, "state": state, "present": True}

        save_snapshot(path, {"version": SNAPSHOT_VERSION, "ts": now, "seen": seen})

    last_seen = {url: {"at": seen[url]["at"], "state": seen[url]["state"]}
                 for url in sorted(seen)}
    truncated = len(last_seen) > LAST_SEEN_CAP
    if truncated:
        last_seen = dict(list(last_seen.items())[:LAST_SEEN_CAP])

    dead_listed = [{"url": u, "name": n} for u, n in sorted(dead.items())]
    return {
        "added": added,
        "died": died,
        "dead": dead_listed,
        "last_seen": last_seen,
        "last_seen_truncated": truncated,
        "snapshot_at": now,
        "prior_snapshot_at": prior.get("ts"),
        "first_snapshot": prior.get("ts") is None,
        "counts": {"endpoints": len(current), "added": len(added),
                   "died": len(died), "dead_listed": len(dead_listed)},
        "coverage": {
            "dead_list_cap": DEAD_LIST_CAP,
            "dead_listed": len(dead_listed),
            "dead_total": dead_total,
            "dead_list_truncated": bool(
                isinstance(dead_total, int) and dead_total >= DEAD_LIST_CAP),
        },
    }
