"""Process-local monthly index over live Transaction entities (matcher).

Why: match.candidates (api/handlers/reconcile.py::handle_match_candidates)
used to reload EVERY live Transaction entity on every call — ~19k rows
on the real store, seconds cold each time — although a row can only
ever match inside its period ± 1 month (dateless rows) or its
± 7-day row-date window (dated rows, whose scan is the row-date
month ± 1 buckets). This module runs the deployed
full scan ONCE, buckets it by "YYYY-MM" (each bucket preserving the
scan's created_at DESC order), and hands the handler only its window
months' lists (or the full ordered list when the artifact has no
period). scripts/measure_match_candidates.py proves the indexed shape:
the WHOLE corpus match runs in ~4s where the per-call reload took ~12s
cold.

Entry shape: exactly the fields the matcher consumes — uuid (plain),
amount, transaction_date, description, account, category — the
entity's `data` fields collapsed, same values the old
`tx.get("data")` reads produced. The handler loop keeps its exact
filter/sort logic; only the tx source changed.

Behavior preservation (differential-tested in
tests/test_matchers_tx_index.py against an inline reimplementation of
the old full-scan loop):

- Amount-None txs are OMITTED at build time. The matcher skips them
  unconditionally (`if tx_amount is None: continue` fires before any
  other logic, in windowed and window-less scans alike), so omitting
  them cannot change any candidate list. The handler loop keeps its
  None guard anyway — belt and braces, dead code when fed by this
  index.
- `MonthIndex.all_txs` IS the deployed `_live_transactions` walk (same
  query, same ORDER BY created_at DESC pagination) minus the
  amount-None entries — the window-less path (artifact without a
  usable period) iterates it verbatim, so enumeration order and the
  stable-sort tie order are identical to the old full scan.
- A windowed row sees `by_month[m]` concatenated for the window's
  months (each bucket = that month's slice of the walk, in walk
  order). Cross-month concatenation order cannot affect results:
  every windowed candidate's transaction_date starts with its month's
  "YYYY-MM-" prefix, and the deployed sort key ends with
  `transaction_date or ""` — two candidates from different months
  always differ at that component (equal date strings imply the same
  month), so the stable sort never falls back to scan order ACROSS
  months. Within a month, bucket order == the full walk restricted to
  that month (restriction preserves order), which is exactly the
  deployed tie order.

Invalidation: a cheap watermark check per get_month_index() call —
`max(seq)` over the CORE change_log (Core.max_change_seq). Transaction
entities live in core.db and every entity insert/update/delete is
trigger-fed into that change_log (schemas/sql/core.sql §CHANGE FEED),
so any Transaction upsert moves the watermark. Soil runs its own
INDEPENDENT feed for relations — the wrong database for this purpose;
tx entity writes never land there. The index is rebuilt when the
watermark moved OR the built snapshot is older than
REBUILD_MAX_AGE (30 min, belt and braces against any write path a
trigger could miss). The watermark is captured BEFORE the walk: an
upsert committing mid-build records a watermark the upsert exceeds,
so the next call rebuilds — never serves a half-built view as fresh.
The billy-importer upserts transactions hourly; a rebuild lands
within one watermark check (~1-2s single query), so the matcher is at
most one import behind, further bounded for console reads by the
candidates_cache TTL (300s) that sits in front of the handler.

Thread safety: a module lock guards the state; a build holds the lock
(build ~1-2s), so concurrent cold calls serialize into ONE build and
warm calls share the result. Prod is one gunicorn worker × 12 threads
— process-local state is service-global there (the same assumption
api/candidates_cache.py makes). Memory: ~19k small dicts plus month
buckets referencing the same dicts — tens of MB, fine.

Single-database assumption: the watermark is compared, not
authenticated — a caller pointing a NEW database at this process must
reset_month_index() first (tests do, via the conftest autouse
fixture; a production restart rebuilds from empty anyway).
"""

import threading
import time

from system.core import get_core

# Seconds a built index may serve without a watermark move (belt and
# braces; see module docstring — the watermark is the real signal).
REBUILD_MAX_AGE = 1800.0

# Deployed scan bounds, moved with _live_transactions from
# api/handlers/reconcile.py (same values, same pagination contract).
_SCAN_PAGE = 500
_SCAN_CAP = 20000

_LOCK = threading.Lock()
_INDEX: "MonthIndex | None" = None


class MonthIndex:
    """A built snapshot: full ordered walk + per-month buckets.

    - all_txs: the deployed created_at DESC walk, amount-None entries
      omitted, entries = matcher-field dicts (see module docstring).
    - by_month: {"YYYY-MM": [entries]} — each month's slice of
      all_txs, SAME order; only txs whose transaction_date can pass a
      real window filter (len >= 8 with '-' at index 7) are bucketed.
    - watermark / built_at: invalidation state, not for consumers.

    Buckets hold REFERENCES to all_txs entries — one dict per tx.
    Treat both as read-only.
    """

    __slots__ = ("by_month", "all_txs", "watermark", "built_at")

    def __init__(self, by_month, all_txs, watermark, built_at):
        self.by_month = by_month
        self.all_txs = all_txs
        self.watermark = watermark
        self.built_at = built_at


def live_transactions(core) -> list[dict]:
    """All live Transaction entities, walked in pages (Core public API).

    Deployed scan order is `ORDER BY created_at DESC`
    (system/core/entity.py query_with_filters) — the matcher's
    enumeration order and stable-sort tie base. Moved here from
    reconcile.py when the index arrived: this module is the single
    owner of the walk, the handler consumes its output both raw
    (window-less) and bucketed (windowed).
    """
    txs: list[dict] = []
    offset = 0
    while offset < _SCAN_CAP:
        page, total = core.entity.query_with_filters(
            entity_type="Transaction",
            include_superseded=False,
            limit=_SCAN_PAGE,
            offset=offset,
        )
        txs.extend(page)
        offset += len(page)
        if len(page) < _SCAN_PAGE or offset >= total:
            break
    return txs


def _build(core) -> MonthIndex:
    """One full walk → MonthIndex (caller holds _LOCK).

    The watermark is read BEFORE the walk so an upsert committing
    mid-build always lands above the recorded watermark (module
    docstring §Invalidation).
    """
    watermark = core.max_change_seq()
    all_txs: list[dict] = []
    by_month: dict[str, list[dict]] = {}
    for tx in live_transactions(core):
        tdata = tx.get("data") or {}
        amount = tdata.get("amount")
        if amount is None:
            # The matcher skips amount-None unconditionally — omitted
            # here; the handler loop's None guard stays as a guard.
            continue
        entry = {
            "uuid": tx["uuid"],
            "amount": amount,
            "transaction_date": tdata.get("transaction_date"),
            "description": tdata.get("description"),
            "account": tdata.get("account"),
            "category": tdata.get("category"),
        }
        all_txs.append(entry)
        tx_date = entry["transaction_date"]
        # Bucket key: exactly the dates that can pass the deployed
        # window filter (`tx_date.startswith("YYYY-MM-")` for some
        # real month) — len >= 8 with '-' at index 7, so "2019-04"
        # (len 7) is NOT bucketed and is also rejected by the window
        # check; "2019-04-extra" IS bucketed and accepted. Anything
        # unbucketed is only ever scanned window-less, where the
        # window filter does not apply.
        if tx_date and len(tx_date) >= 8 and tx_date[7] == "-":
            by_month.setdefault(tx_date[:7], []).append(entry)
    return MonthIndex(
        by_month=by_month,
        all_txs=all_txs,
        watermark=watermark,
        built_at=time.monotonic(),
    )


def get_month_index(core=None) -> MonthIndex:
    """The process-local MonthIndex, rebuilt when stale.

    `core` (optional): the caller's open Core session — the matcher
    handler passes its own so no second connection is opened; when
    None, a fresh get_core() session serves the check/build.

    Freshness: watermark unchanged (Core change_log max(seq)) AND age
    < REBUILD_MAX_AGE → served as-is; otherwise rebuilt under the
    lock (concurrent cold calls serialize into one build).
    """
    global _INDEX
    if core is None:
        with get_core() as owned:
            return get_month_index(owned)
    with _LOCK:
        index = _INDEX
        if (index is not None
                and index.watermark == core.max_change_seq()
                and time.monotonic() - index.built_at < REBUILD_MAX_AGE):
            return index
        _INDEX = _build(core)
        return _INDEX


def reset_month_index() -> None:
    """Drop the cached index (tests; a restart rebuilds from empty anyway).

    The watermark is compared, not authenticated: pointing a DIFFERENT
    database at this process must reset first (single-database
    assumption, module docstring).
    """
    global _INDEX
    with _LOCK:
        _INDEX = None
