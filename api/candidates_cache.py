"""In-process TTL cache for match.candidates results (console reads).

The console's reconciliation disposition queue surfaces the top matcher
proposals for every open statement row. The matcher call is O(all live
transactions) — seconds on the real store — and the old screen re-paid
it on every re-render. This cache keys entries by
(artifact uuid, content_version) so:

- paging / re-rendering within the TTL re-serves the stored proposals;
- a re-extraction (new content_version) misses by construction and
  recomputes — the key change IS the invalidation;
- writes that could stale the proposals (reconcile / unreconcile /
  explain family / stmt.meaning's ranking-boost edit) drop the
  artifact's entries eagerly via invalidate().

Strictly the proposals depend only on the artifact's extracted rows and
the live transaction set — neither of which a reconcile touches — so
the eager invalidation is hygiene (cheap, and keeps the "what the
operator saw" story simple). The TTL bounds every other staleness case.

Single-process by design: the deployed service is one gunicorn worker
(gthread), so process-local is service-global. A multi-worker deploy
would merely widen staleness to the TTL — never correctness, because
entries are content_version-keyed.

Thread safety: a lock guards get/put/invalidate (gunicorn gthread runs
requests on a thread pool).
"""

import threading
import time

# Seconds a candidates entry stays fresh.
TTL_SECONDS = 300.0

# Entry cap (artifacts are few; this is a memory guard, not a working
# set limit). Eviction is oldest-expiry first.
_MAX_ENTRIES = 32

# (artifact_plain, content_version) -> (expires_at, handler rows list).
_CACHE: dict[tuple[str, str], tuple[float, list]] = {}
_LOCK = threading.Lock()


def get_candidates(artifact_plain: str, content_version: str) -> list | None:
    """Cached matcher rows for one artifact version, or None on miss/expiry."""
    key = (artifact_plain, content_version)
    now = time.monotonic()
    with _LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, rows = entry
        if now >= expires_at:
            _CACHE.pop(key, None)
            return None
        return rows


def put_candidates(
    artifact_plain: str, content_version: str, rows: list
) -> None:
    """Store one artifact version's matcher rows (replaces any entry)."""
    key = (artifact_plain, content_version)
    with _LOCK:
        _CACHE[key] = (time.monotonic() + TTL_SECONDS, rows)
        while len(_CACHE) > _MAX_ENTRIES:
            oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest, None)


def invalidate_candidates(artifact_plain: str) -> None:
    """Drop every cached entry for one artifact (any content_version)."""
    with _LOCK:
        for key in [k for k in _CACHE if k[0] == artifact_plain]:
            _CACHE.pop(key, None)
