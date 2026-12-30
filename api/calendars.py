"""Calendar container identity and membership (Calendar entity slice, 2026-12-04).

The Calendar entity is the container analogue for Event entities
(ConversationLog precedent): one Calendar per (source, account,
calendar_id), member events associate via their flat calendar_id — no
items array (RFC-016 §10.2 association-rides-the-key precedent).

Scope semantics:
- The calendar's data.scopes is the blanket decision for its stream.
- At ingestion, an Event inherits the calendar's decision unless a more
  specific series/instance decision exists (api#94) — and the
  fail-closed Triage stamp ([<triage>]) is NOT a decision, so a decided
  calendar beats the policy default for recurring instances too.
- A calendar relabel may backfill to existing members through an
  explicit operator-confirmed member cascade (handle_edit
  cascade_members) — the api#94 series sweep with an opt-in gate,
  because a calendar's blast radius is a whole calendar (O&K: 18.5k
  events; blanket relabels of that size must never be an accident).
"""

from __future__ import annotations

from utils import uid

# Natural-key fields shared between a Calendar entity and its member
# Event entities (stored flat in entity.data on both sides).
CALENDAR_KEY_FIELDS = ("source", "account", "calendar_id")


def calendar_key(data: dict) -> dict | None:
    """The (source, account, calendar_id) triple of an entity payload.

    Args:
        data: entity data dict (the merged data+metadata view for provider
            yields — same convention as series_key).

    Returns:
        The key dict when all three fields are non-empty strings, else
        None — a payload without the full triple is not calendar-bound.
    """
    key = {}
    for field in CALENDAR_KEY_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            return None
        key[field] = value
    return key


def calendar_members(core, key: dict, exclude_uuid: str | None = None) -> list:
    """Live member events of one calendar (raw rows: uuid, data, hash, created_at).

    Args:
        core: open Core context (caller manages ``with get_core()``).
        key: {source, account, calendar_id} — all three match by equality.
        exclude_uuid: optional uuid to leave out (the edit target).

    Returns:
        List of sqlite3.Row, live only (superseded_by IS NULL). hash is
        the row's pre-write chain hash — the member sweep's delta parent
        (api#118).
    """
    sql = """
        SELECT uuid, data, hash, created_at FROM entity
        WHERE type = 'Event' AND superseded_by IS NULL
          AND json_extract(data, '$.source') = ?
          AND json_extract(data, '$.account') = ?
          AND json_extract(data, '$.calendar_id') = ?
    """
    params: list = [key["source"], key["account"], key["calendar_id"]]
    if exclude_uuid:
        sql += " AND uuid NOT IN (?, ?)"
        params.extend([exclude_uuid, uid.add_core_prefix(exclude_uuid)])
    sql += " ORDER BY created_at DESC"
    return core._conn.execute(sql, params).fetchall()


def calendar_member_stats(core, key: dict) -> dict:
    """Blast radius for the Calendar backfill dialog: live member count.

    Args:
        core: open Core context (caller manages ``with get_core()``).
        key: {source, account, calendar_id} (see calendar_key).

    Returns:
        {"count": <live member event count>}.
    """
    row = core._conn.execute(
        """SELECT COUNT(*) AS n FROM entity
           WHERE type = 'Event' AND superseded_by IS NULL
             AND json_extract(data, '$.source') = ?
             AND json_extract(data, '$.account') = ?
             AND json_extract(data, '$.calendar_id') = ?""",
        [key["source"], key["account"], key["calendar_id"]],
    ).fetchone()
    return {"count": row["n"]}
