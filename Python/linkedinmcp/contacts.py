"""Read helpers behind the read-only MCP tools: contacts (`analysis` +
`extracted`), their conversations (`messages`), and the touch-due list --
shared here so `list_contacts`, `get_contact` and `mcp_server.py`'s tool
wrappers never build a contact's shape three slightly different ways.

Every returned dict is built as an explicit whitelist, never `{**data,
...}`: `analysis` carries `email1`, `email2` and the tracker copy's
addresses, `extracted` carries `email` and `phoneNumbers`, and none may reach
an MCP caller. The readers that do return addresses are `recipients`, for
`create_document_links`; `addresses`, `with_addresses` and `address_book`,
for `emails.py`, `tracker.py` and the contact page. `summary` -- up to 35 KB
on `analysis` -- is truncated by `get_contact` unless `full=True`, and
`list_contacts` never asks Firestore for it at all (its `.select([...])`
never names it).

A contact is created here by `add_person` only, for a person who is not on
LinkedIn (`lib.contacts.on_linkedin`). Every other write merges onto an
existing document.

`db` is always an explicit parameter and `now` is always passed in rather
than read from the wall clock (contract §0). Every query is single-field --
one equality/range `where`, or one single-field `order_by` -- with a second
filter, the final sort, and the limit clamp all done in Python, the same
discipline `queue.py` and `decisions.py` follow.

`pipeline` (`get_conversation`'s `load_messages`/`build_transcripts`) is
imported inside the function that needs it, not at module level -- it alone
costs ~0.8 s to import (`google.genai`), the same reasoning `clients.py`'s
docstring gives for `gemini_client`. `functions.HANDLING_HOLDS` and
`google.cloud.firestore_v1.base_query.FieldFilter` are imported inside
`list_contacts` for the same "importing this module opens nothing" reason,
even though neither is actually heavy on its own.
"""

import itertools
import re
import secrets
import unicodedata
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from lib.contacts import EMAIL_ID_PREFIX, activity_key, headline, on_linkedin, profile_url
from linkedinmcp import documents, fetch_queue, queue

ANALYSIS_COLLECTION = "analysis"
EXTRACTED_COLLECTION = "extracted"
COMMUNICATIONS_COLLECTION = "communications"

#: Documents read by id, this many per `get_all` -- the tagged contacts of
#: `list_contacts(tags=...)` and a `contact_report` page's joins -- as
#: `pipeline.load_contacts` pages `analysis`.
_ID_PAGE = 250

#: The pipeline stages `contact_report` filters on -- `pipeline.Stage`,
#: written out because importing `pipeline` costs ~0.8 s.
REPORT_STAGES = frozenset({"lead", "prospect", "soft_no", "reject", "not_relevant", "unknown"})

#: The `handling` values `contact_report` filters on: the two holds
#: `functions.HANDLING_HOLDS` names.
REPORT_HANDLING = frozenset({"exclude", "manual"})

#: What `contact_report` calls an empty or missing field, in a filter and in
#: `counts`.
NONE = "none"

REPORT_COLUMNS = (
    "doc_id", "name", "category", "handling", "pipeline_stage",
    "date_connected", "last_sent_date", "last_received_date",
)

REPORT_MAX_ROWS = 500

#: The email fields `analysis` holds. A person's third address is in the tracker copy.
EMAIL_FIELDS = ("email1", "email2")

#: The most values one Firestore `in` filter takes.
_IN_MAX = 30

_REPORT_FIELDS = (
    "firstName", "lastName", "industry", "handling", "pipeline_stage", "last_sent_date", "last_reply_date",
)

#: What `list_contacts` ever asks Firestore for -- exactly the row's source
#: fields, and every field every Python-side filter (`industry`, `since`,
#: `needs_touch`) reads. Never `summary`, never `email*`/`phone*`. The same
#: list is used for every query branch, so every branch reads the identical
#: shape regardless of which filter went to the server.
_ROW_FIELDS = (
    "firstName", "lastName", "industry", "function", "seniority",
    "pipeline_stage", "pipeline_reason", "sent_total", "replied_total",
    "last_sent_date", "last_reply_date", "handling", "profileUrl", "linkedin_starred",
    "company", "next_step", "follow_up_on", "tracker",
)

#: What `list_contacts` asks `extracted` for: `fullName` (`_name`) and both
#: fields `headline` reads. The whole `miniProfile` map, not
#: `miniProfile.headline`, as `webapp/projection.py` selects it:
#: `tests/linkedinmcp/fake_firestore.py` projects top-level fields only, and a
#: page is at most 100 documents. Only `headline` leaves the map.
_EXTRACTED_ROW_FIELDS = ("fullName", "occupation", "miniProfile")


def _iso_local(value: datetime | None, tz: str) -> str | None:
    """`value` converted into `tz` and formatted as ISO 8601, or `None`.

    Every contact-facing datetime this module returns uses this -- the
    service's stated convention (`get_status`'s own docstring) that every
    date it reports is in `settings.tz`. `get_conversation`'s message dates
    are the one documented exception; see `_iso_utc`.
    """
    if value is None:
        return None
    return value.astimezone(ZoneInfo(tz)).isoformat()


def _iso_utc(value: datetime | None) -> str | None:
    """`value` as ISO 8601, unconverted. Stored datetimes are already
    timezone-aware UTC (contract §0), so this is just `.isoformat()` --
    used only by `get_conversation`, whose dates the brief states are UTC,
    unlike every contact-facing date `_iso_local` handles.
    """
    if value is None:
        return None
    return value.isoformat()


def _name(analysis: dict, extracted: dict) -> str | None:
    """`firstName` + `lastName` from `analysis`, joined and trimmed,
    whenever either is non-blank (so a document holding only one of the two
    still yields a usable name); otherwise `fullName` from `extracted`;
    otherwise `None`.
    """
    first = (analysis.get("firstName") or "").strip()
    last = (analysis.get("lastName") or "").strip()
    joined = " ".join(part for part in (first, last) if part)
    if joined:
        return joined
    return extracted.get("fullName") or None


def _row(doc_id: str, analysis: dict, extracted: dict, tz: str) -> dict:
    """The shape `list_contacts` returns per contact, and the base every
    `get_contact` row extends with a few more keys. `starred: true` is added
    only for a contact whose LinkedIn conversation is starred (`stars.py`).
    `next_step` and `follow_up_on` are the tracker's for a person in it.
    """
    step = follow_up(analysis)
    row = {
        "doc_id": doc_id,
        "name": _name(analysis, extracted),
        "headline": headline(extracted),
        "industry": analysis.get("industry"),
        "function": analysis.get("function"),
        "seniority": analysis.get("seniority"),
        "stage": analysis.get("pipeline_stage"),
        "stage_reason": analysis.get("pipeline_reason"),
        "sent_total": analysis.get("sent_total"),
        "replied_total": analysis.get("replied_total"),
        "last_sent_date": _iso_local(analysis.get("last_sent_date"), tz),
        "last_reply_date": _iso_local(analysis.get("last_reply_date"), tz),
        "handling": analysis.get("handling"),
        "profile_url": profile_url(doc_id, analysis.get("profileUrl")),
        "company": analysis.get("company"),
        "next_step": step["next_step"],
        "follow_up_on": step["follow_up_on"],
    }
    if analysis.get("linkedin_starred") is True:
        row["starred"] = True
    return row


def newest_talk(db) -> dict[str, tuple[datetime, datetime | None]]:
    """For each contact with an email, a call or a meeting: when the newest
    was, and when they last wrote an email themself. Reads the whole
    collection, three fields of it: it holds the mail of about a hundred people."""
    newest: dict[str, tuple[datetime, datetime | None]] = {}
    fields = ["contact_doc_ids", "from_doc_ids", "timestamp"]
    for snapshot in db.collection(COMMUNICATIONS_COLLECTION).select(fields).stream():
        body = snapshot.to_dict() or {}
        at = body.get("timestamp")
        if at is None:
            continue
        for doc_id in body.get("contact_doc_ids") or []:
            last, wrote = newest.get(doc_id, (at, None))
            if doc_id in (body.get("from_doc_ids") or []):
                wrote = max(at, wrote or at)
            newest[doc_id] = (max(last, at), wrote)
    return newest


def _latest(key: tuple, talk: tuple | None) -> tuple:
    """`activity_key`'s sort key, with the contact's newest email, call or meeting."""
    if talk is None:
        return key
    return (True, max(key[1], talk[0]) if key[0] else talk[0])


def _local_midnight(value, tz: str) -> datetime:
    """Local midnight of `value` -- a `date`, a `datetime` (its time
    component is dropped), or an ISO date string -- in the IANA zone `tz`.

    Raises `ValueError` for a string that is not a valid ISO date. Left to
    propagate: `list_contacts` is a plain helper, not an MCP tool, so
    contract §4's never-raise rule does not bind it -- the tool wrapper in
    `mcp_server.py` is what turns this into `{"ok": false, ...}`.
    """
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return datetime(value.year, value.month, value.day, tzinfo=ZoneInfo(tz))


def _needs_touch(doc_id: str, analysis: dict, *, now: datetime, settings, open_ids: set, holds) -> bool:
    """The full `needs_touch` predicate -- every one of the brief's six
    conditions, applied together whether or not `needs_touch` was the
    server-side filter (it only ever applies `pipeline_stage == "prospect"`,
    a subset of this).

    Every date comparison guards its `None` side first: a contact missing
    `last_sent_date` or `last_reply_date` must be excluded (or pass, for a
    missing `last_reply_date`), never raise `TypeError` from comparing
    `None`.
    """
    if analysis.get("pipeline_stage") != "prospect":
        return False
    last_sent = analysis.get("last_sent_date")
    if last_sent is None or last_sent > now - timedelta(days=settings.min_days_between_touches):
        return False
    last_reply = analysis.get("last_reply_date")
    if last_reply is not None and last_reply >= last_sent:
        return False
    if (analysis.get("sent_total") or 0) >= settings.max_touches:
        return False
    if str(analysis.get("handling") or "").strip().lower() in holds:
        return False
    if doc_id in open_ids:
        return False
    return True


def _opened_unanswered(doc_id: str, analysis: dict, opened_at: datetime, *, open_ids: set, holds) -> bool:
    """Opened a document after the last message either way, not held back,
    nothing queued. Any stage, no wait: an emailed contact may have no
    LinkedIn message at all."""
    for field in ("last_sent_date", "last_reply_date"):
        if analysis.get(field) is not None and analysis[field] >= opened_at:
            return False
    if str(analysis.get("handling") or "").strip().lower() in holds:
        return False
    return doc_id not in open_ids


def _replied_after(analysis: dict, sent_at: datetime) -> bool:
    """Whether the contact's newest reply came after `sent_at`."""
    last_reply = analysis.get("last_reply_date")
    return last_reply is not None and last_reply > sent_at


def list_contacts(
    db, settings, now, *, stage=None, industry=None, since=None, needs_touch=False, limit=25,
    tags=None, replied=None, opened_document=False, starred=False,
) -> list[dict]:
    """Contact rows, newest activity first, at most `limit` (clamped 1..100).

    ONE Firestore query, chosen by priority -- `stage`, then `industry`,
    then `needs_touch`, then `since` -- or, with none of them, two: the
    newest `limit` by `last_reply_date` and the newest `limit` by
    `last_sent_date`, merged, which between them hold the `limit` most
    recently active (the later of the two dates). Every other requested
    filter (and the full `needs_touch` predicate, even when it WAS the
    server-side filter) is applied in Python, and the page re-sorted by
    "most recent activity" before the limit is taken. See the module
    docstring for why every branch `.select()`s the identical field list.

    With `tags` (already cleaned) the contacts come from the queue instead:
    those sent a message carrying all of them (`queue.tagged_sends`), read
    by id in pages of 250, every other filter -- `stage` included -- applied
    in Python. Each row then adds `tagged`: when the newest such message
    went, and whether they replied after it; `replied` keeps those who did
    (`True`) or did not (`False`).

    `opened_document` keeps the contacts who opened a document sublink and
    have not been written to or answered since (`_opened_unanswered`); without
    `tags` they are read by id, and the page is sorted by the open, newest
    first. Every row of a contact with a counted open adds
    `last_document_open_at` and `last_opened_document`.

    `starred` keeps the contacts marked `linkedin_starred` by the last
    `stars.get_stars` read.

    `since` accepts a `date`, a `datetime` (time-of-day ignored) or an ISO
    date string, and means local midnight of that date in `settings.tz`. A
    contact with no `last_reply_date` never matches an explicit `since`.

    Emails, calls and meetings count as activity (`newest_talk`), and an email
    from the contact as a reply for `since`: without that, someone who is only
    emailed would be missing from the page or below it. A row with one adds
    `last_talked_at`. `needs_touch`, `replied` and `opened_document` look at
    LinkedIn alone.

    The page's `extracted` documents (for `name`/`headline`) are fetched
    with ONE `db.get_all(refs, field_paths=[...])` after filtering, sorting
    and limiting -- never one read per candidate, and never for a row that
    was going to be filtered or paged out anyway.
    """
    from google.cloud.firestore_v1.base_query import FieldFilter

    clamped_limit = max(1, min(100, limit))
    since_bound = _local_midnight(since, settings.tz) if since is not None else None
    collection = db.collection(ANALYSIS_COLLECTION)
    fields = list(_ROW_FIELDS)
    tagged = queue.tagged_sends(db, tags) if tags else None
    opened = documents.opened_by_contact(db, settings)
    talks = newest_talk(db)
    also: list[str] = []  # contacts the query on LinkedIn dates cannot find

    if tagged is not None:
        queries = []
        primary = "tags"
    elif opened_document:
        queries = []
        primary = "opened"
    elif starred:
        queries = [collection.where(filter=FieldFilter("linkedin_starred", "==", True))]
        primary = "starred"
    elif stage is not None:
        queries = [collection.where(filter=FieldFilter("pipeline_stage", "==", stage))]
        primary = "stage"
    elif industry is not None:
        queries = [collection.where(filter=FieldFilter("industry", "==", industry))]
        primary = "industry"
    elif needs_touch:
        queries = [collection.where(filter=FieldFilter("pipeline_stage", "==", "prospect"))]
        primary = "needs_touch"
    elif since_bound is not None:
        queries = [collection.where(filter=FieldFilter("last_reply_date", ">=", since_bound))]
        primary = "since"
        also = [doc_id for doc_id, (_at, wrote_at) in talks.items() if wrote_at and wrote_at >= since_bound]
    else:
        queries = [
            collection.order_by(field, direction="DESCENDING").limit(clamped_limit)
            for field in ("last_reply_date", "last_sent_date")
        ]
        primary = None
        also = sorted(talks, key=lambda doc_id: talks[doc_id][0], reverse=True)[:clamped_limit]

    if primary in ("tags", "opened"):
        rows = []
        for chunk in itertools.batched(sorted(tagged if tagged is not None else opened), _ID_PAGE):
            snapshots = db.get_all([collection.document(doc_id) for doc_id in chunk], field_paths=fields)
            rows.extend((snapshot.id, snapshot.to_dict() or {}) for snapshot in snapshots if snapshot.exists)
        if tagged is not None and replied is not None:
            rows = [(doc_id, data) for doc_id, data in rows if _replied_after(data, tagged[doc_id]) == replied]
    else:
        found = {snapshot.id: snapshot.to_dict() or {} for query in queries for snapshot in query.select(fields).stream()}
        missing = [collection.document(doc_id) for doc_id in also if doc_id not in found]
        for snapshot in db.get_all(missing, field_paths=fields) if missing else ():
            if snapshot.exists:
                found[snapshot.id] = snapshot.to_dict() or {}
        rows = list(found.items())

    if starred and primary != "starred":
        rows = [(doc_id, data) for doc_id, data in rows if data.get("linkedin_starred") is True]
    if stage is not None and primary != "stage":
        rows = [(doc_id, data) for doc_id, data in rows if data.get("pipeline_stage") == stage]
    if industry is not None and primary != "industry":
        rows = [(doc_id, data) for doc_id, data in rows if data.get("industry") == industry]
    if since_bound is not None and primary != "since":
        rows = [
            (doc_id, data)
            for doc_id, data in rows
            if any(at and at >= since_bound for at in (data.get("last_reply_date"), talks.get(doc_id, (None, None))[1]))
        ]
    if needs_touch:
        import functions

        open_ids = queue.open_contact_ids(db)
        holds = functions.HANDLING_HOLDS
        rows = [
            (doc_id, data)
            for doc_id, data in rows
            if _needs_touch(doc_id, data, now=now, settings=settings, open_ids=open_ids, holds=holds)
        ]

    if opened_document:
        import functions

        open_ids = queue.open_contact_ids(db)
        rows = [
            (doc_id, data)
            for doc_id, data in rows
            if doc_id in opened
            and _opened_unanswered(doc_id, data, opened[doc_id]["at"], open_ids=open_ids, holds=functions.HANDLING_HOLDS)
        ]
        rows.sort(key=lambda pair: opened[pair[0]]["at"], reverse=True)
    else:
        rows.sort(key=lambda pair: _latest(activity_key(pair[1]), talks.get(pair[0])), reverse=True)
    page = rows[:clamped_limit]

    extracted_by_id: dict[str, dict] = {}
    if page:
        refs = [db.collection(EXTRACTED_COLLECTION).document(doc_id) for doc_id, _data in page]
        for snapshot in db.get_all(refs, field_paths=list(_EXTRACTED_ROW_FIELDS)):
            if snapshot.exists:
                extracted_by_id[snapshot.id] = snapshot.to_dict() or {}

    result = [_row(doc_id, data, extracted_by_id.get(doc_id, {}), settings.tz) for doc_id, data in page]
    for row in result:
        if row["doc_id"] in talks:
            row["last_talked_at"] = _iso_local(talks[row["doc_id"]][0], settings.tz)
        if row["doc_id"] in opened:
            row["last_document_open_at"] = _iso_local(opened[row["doc_id"]]["at"], settings.tz)
            row["last_opened_document"] = opened[row["doc_id"]]["document"]
    if tagged is not None:
        for row, (doc_id, data) in zip(result, page, strict=True):
            row["tagged"] = {
                "sent_at": _iso_local(tagged[doc_id], settings.tz),
                "replied": _replied_after(data, tagged[doc_id]),
            }
    return result


def report_filter(value, name: str, *, allowed=None) -> list[str] | None:
    """One `contact_report` filter as the tool received it -- `"All"`, one
    value or a list -- as the list of values to keep, or `None` for all.

    `"all"` in any case, alone or in the list, means all. Every value is
    trimmed, and `none` in any case stands for an empty field. With
    `allowed`, values are lowercased and each must be `none` or one of
    `allowed`. Raises `ValueError` for an empty list, a blank value, or a
    value `allowed` does not hold.
    """
    items = [str(item).strip() for item in ([value] if isinstance(value, str) else value)]
    if any(item.lower() == "all" for item in items):
        return None
    if not items or not all(items):
        raise ValueError(f'{name}: name at least one value, or pass "All".')
    if allowed is None:
        return list(dict.fromkeys(NONE if item.lower() == NONE else item for item in items))
    items = list(dict.fromkeys(item.lower() for item in items))
    unknown = [item for item in items if item != NONE and item not in allowed]
    if unknown:
        raise ValueError(f"{name}: {', '.join(unknown)} is not one of {', '.join(sorted(allowed | {NONE}))}.")
    return items


def _report_values(analysis: dict) -> tuple[str | None, str | None, str | None]:
    """The contact's category, handling (trimmed and lowercased) and
    pipeline stage, each `None` when empty."""
    handling = str(analysis.get("handling") or "").strip().lower()
    return analysis.get("industry") or None, handling or None, analysis.get("pipeline_stage") or None


def fields_by_id(db, collection_name: str, doc_ids: list[str], fields: list[str]) -> dict[str, dict]:
    """`{doc_id: {field: value}}` of `fields`, for each of `doc_ids` whose
    document exists -- `get_all` in pages of `_ID_PAGE`."""
    collection = db.collection(collection_name)
    found = {}
    for chunk in itertools.batched(doc_ids, _ID_PAGE):
        for snapshot in db.get_all([collection.document(doc_id) for doc_id in chunk], field_paths=fields):
            if snapshot.exists:
                found[snapshot.id] = snapshot.to_dict() or {}
    return found


def _lh_connected_at(extracted: dict) -> datetime | None:
    """LinkedIn Helper's `connect.connectedAt` from `extracted`, milliseconds
    since the epoch, as a UTC datetime -- `None` for a value that is not an
    integer or is out of range, the values `webapp/projection.py`'s
    `load_frame` drops too. The whole `connect` map is read, not the nested
    path: `tests/linkedinmcp/fake_firestore.py` projects top-level fields
    only.
    """
    connect = extracted.get("connect")
    value = connect.get("connectedAt") if isinstance(connect, dict) else None
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _tally(values, requested: list[str] | None) -> dict[str, int]:
    """How many of `values` hold each value, an empty one counted as
    `none` -- every `requested` value listed, even at 0."""
    counts = dict.fromkeys(requested or (), 0)
    for value in values:
        counts[value or NONE] = counts.get(value or NONE, 0) + 1
    return counts


def contact_report(
    db, settings, *, categories=None, handling=None, stages=None, offset: int = 0, limit: int = REPORT_MAX_ROWS,
) -> dict:
    """Every `analysis` contact matching all three filters -- each a list
    from `report_filter`, or `None` for all -- most recently active first
    (`activity_key`), ties by `doc_id`, one page of `limit` rows from
    `offset`.

    ONE `analysis` query, `select`ing `_REPORT_FIELDS`: `industry in
    categories` when that is a list of at most `_IN_MAX` without `none`,
    else the whole collection; every filter is then applied in Python. For
    the page only, `fetch_queue` and `extracted` are read with one `get_all`
    each: `date_connected` is `fetch_queue.connected_at` (set for the
    connections `get_contacts` queued), else LinkedIn Helper's
    `connect.connectedAt` (`_lh_connected_at`), the order
    `webapp/projection.py`'s `load_frame` uses -- on 2026-09-16 the first
    covered 648 contacts and the second 2,158, none in both. The name falls
    back to `extracted.fullName` for a row with no `firstName`/`lastName`.

    Returns `total`, `offset`, `next_offset` (`None` on the last page),
    `counts` (by category, stage and handling over the whole filtered set;
    only when `offset` is 0), `columns` (`REPORT_COLUMNS`) and `rows`, one
    list per contact in that column order, dates in `settings.tz`. Raises
    `ValueError` for a negative `offset` or a `limit` outside 1 to
    `REPORT_MAX_ROWS`.
    """
    if offset < 0:
        raise ValueError("offset must be 0 or more.")
    if not 1 <= limit <= REPORT_MAX_ROWS:
        raise ValueError(f"limit must be 1 to {REPORT_MAX_ROWS}.")

    from google.cloud.firestore_v1.base_query import FieldFilter

    query = db.collection(ANALYSIS_COLLECTION)
    if categories is not None and NONE not in categories and len(categories) <= _IN_MAX:
        query = query.where(filter=FieldFilter("industry", "in", categories))

    matched = []
    for snapshot in query.select(list(_REPORT_FIELDS)).stream():
        data = snapshot.to_dict() or {}
        category, hold, stage = _report_values(data)
        if categories is not None and (category or NONE) not in categories:
            continue
        if handling is not None and (hold or NONE) not in handling:
            continue
        if stages is not None and (stage or NONE) not in stages:
            continue
        matched.append((snapshot.id, data))

    # Two stable sorts: `doc_id` breaks every tie in activity.
    matched.sort(key=lambda pair: pair[0])
    matched.sort(key=lambda pair: activity_key(pair[1]), reverse=True)

    page = matched[offset:offset + limit]
    page_ids = [doc_id for doc_id, _data in page]
    queued_by_id = fields_by_id(db, fetch_queue.FETCH_COLLECTION, page_ids, ["connected_at"])
    extracted_by_id = fields_by_id(db, EXTRACTED_COLLECTION, page_ids, ["fullName", "connect"])

    rows = []
    for doc_id, data in page:
        category, hold, stage = _report_values(data)
        extracted = extracted_by_id.get(doc_id, {})
        connected_at = queued_by_id.get(doc_id, {}).get("connected_at")
        if connected_at is None:
            connected_at = _lh_connected_at(extracted)
        rows.append([
            doc_id, _name(data, extracted), category, hold, stage,
            _iso_local(connected_at, settings.tz),
            _iso_local(data.get("last_sent_date"), settings.tz),
            _iso_local(data.get("last_reply_date"), settings.tz),
        ])

    report = {
        "total": len(matched),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(matched) else None,
    }
    if offset == 0:
        values = [_report_values(data) for _doc_id, data in matched]
        report["counts"] = {
            "by_category": _tally((value[0] for value in values), categories),
            "by_stage": _tally((value[2] for value in values), stages),
            "by_handling": _tally((value[1] for value in values), handling),
        }
    report["columns"] = list(REPORT_COLUMNS)
    report["rows"] = rows
    return report


def get_contact(db, settings, doc_id: str, *, full: bool = False) -> dict | None:
    """One contact's full detail, or `None` when `analysis/{doc_id}` does
    not exist.

    The row shape (see `_row`) plus `pipeline_classified_at`,
    `intro_sent_at` (ISO strings in `settings.tz`), `summary` (truncated to
    4,000 characters unless `full=True`), `summary_truncated`, and `queue`
    -- the contact's queue items via `queue.items_for_contact` (already
    newest-`created_at`-first), narrowed to the documented seven keys and
    capped at 10.

    Reads the FULL `analysis` and `extracted` documents (no `.select()`),
    since `summary` and the two extra dates are not in `_ROW_FIELDS` -- so,
    unlike `list_contacts`, this function must build its result as an
    explicit whitelist rather than ever spreading the raw document: both
    documents carry `email*`/`phone*` fields this must never return.
    """
    snapshot = db.collection(ANALYSIS_COLLECTION).document(doc_id).get()
    if not snapshot.exists:
        return None
    analysis = snapshot.to_dict() or {}

    extracted_snapshot = db.collection(EXTRACTED_COLLECTION).document(doc_id).get()
    extracted = extracted_snapshot.to_dict() or {} if extracted_snapshot.exists else {}

    row = _row(doc_id, analysis, extracted, settings.tz)
    step = follow_up(analysis)

    summary = analysis.get("summary") or ""
    truncated = not full and len(summary) > 4000
    if truncated:
        summary = summary[:4000]

    queue_rows = [
        {
            "id": item["id"],
            "kind": item.get("kind"),
            "status": item.get("status"),
            "due_at": _iso_local(item.get("due_at"), settings.tz),
            "created_by": item.get("created_by"),
            "text": item.get("text"),
            "tags": item.get("tags") or [],
        }
        for item in queue.items_for_contact(db, doc_id)[:10]
    ]

    row.update(
        {
            "pipeline_classified_at": _iso_local(analysis.get("pipeline_classified_at"), settings.tz),
            "intro_sent_at": _iso_local(analysis.get("intro_sent_at"), settings.tz),
            "summary": summary,
            "summary_truncated": truncated,
            "queue": queue_rows,
            "notes": analysis.get("notes"),
            "follow_up_source": step["source"],
            "tracker_status": step["status"],
            "tracker_read_at": _iso_local(step["read_at"], settings.tz),
        }
    )
    return row


def conversation(db, doc_id: str, *, max_chars: int = 20000) -> dict | None:
    """The contact's whole history on every channel, or `None` when there is
    nothing readable (`pipeline.build_transcripts` says what is left out).

    `transcript` is cut to its LAST `max_chars` characters, so the newest
    stays, with `truncated = True` when that cut anything. `message_count`
    counts the stored documents, readable or not; `channels` counts the
    readable entries of each channel. `chat_ids` are the LinkedIn chats, sorted.
    `newest_inbound_date` is ISO UTC: the one date in this module not shown
    in `settings.tz`. `entries` is never cut.
    """
    import pipeline

    messages = pipeline.load_messages(db.collection(pipeline.MESSAGES_COLLECTION), [doc_id])
    others = pipeline.load_communications(db.collection(pipeline.COMMUNICATIONS_COLLECTION), [doc_id])
    entry = pipeline.build_transcripts(messages, others).get(doc_id)
    if entry is None:
        return None
    bodies = [document.to_dict() or {} for document in messages]
    return {
        "doc_id": doc_id,
        "transcript": entry["transcript"][-max_chars:],
        "truncated": len(entry["transcript"]) > max_chars,
        "message_count": len(messages) + len(others),
        "inbound_total": entry["inbound_total"],
        "newest_inbound_date": _iso_utc(entry["newest_inbound_date"]),
        "chat_ids": sorted({body["chat_id"] for body in bodies if body.get("chat_id")}),
        "channels": dict(Counter(item["channel"] for item in entry["entries"])),
        "entries": entry["entries"],
    }


def get_conversation(db, doc_id: str, *, max_chars: int = 20000) -> dict | None:
    """`conversation` without its `entries`: what the MCP returns."""
    found = conversation(db, doc_id, max_chars=max_chars)
    if found is not None:
        del found["entries"]
    return found


#: What a person can log by hand, each a note of theirs.
LOGGED_CHANNELS = ("call", "meeting")


def log_communication(
    db, doc_id: str, channel: str, day: date, note: str, *, created_by: str, tz: str, now: datetime,
) -> str | None:
    """Add a call or a meeting to the contact's conversation and return its id,
    or `None` when there is no such contact. It is stored at noon of its day in
    `tz`, one of today at `now`: noon could come before a message it answers.
    Raises `ValueError` naming a bad field: another channel, a day after today,
    or an empty note."""
    if channel not in LOGGED_CHANNELS:
        raise ValueError("channel")
    today = now.astimezone(ZoneInfo(tz)).date()
    if day > today:
        raise ValueError("date")
    if not note.strip():
        raise ValueError("note")
    if not db.collection(ANALYSIS_COLLECTION).document(doc_id).get().exists:
        return None
    entry_id = f"log.{uuid.uuid4().hex}"
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo(tz)).astimezone(UTC)
    db.collection(COMMUNICATIONS_COLLECTION).document(entry_id).create({
        "channel": channel, "contact_doc_ids": [doc_id], "is_sender": None, "timestamp": now if day == today else noon, "text": note.strip(),
        "created_by": created_by, "created_at": now,
    })
    return entry_id


def remove_logged(db, doc_id: str, entry_id: str) -> bool:
    """Delete a call or a meeting of this contact. An email, or an entry of
    somebody else, stays and gives `False`."""
    reference = db.collection(COMMUNICATIONS_COLLECTION).document(entry_id)
    snapshot = reference.get()
    entry = (snapshot.to_dict() or {}) if snapshot.exists else {}
    if entry.get("channel") not in LOGGED_CHANNELS or entry.get("contact_doc_ids") != [doc_id]:
        return False
    reference.delete()
    return True


def names_of(db, analysis: dict[str, dict]) -> dict[str, str | None]:
    """`{doc_id: name}` for `analysis` rows, `extracted.fullName` the fallback."""
    extracted = fields_by_id(db, EXTRACTED_COLLECTION, list(analysis), ["fullName"])
    return {doc_id: _name(data, extracted.get(doc_id, {})) for doc_id, data in analysis.items()}


def contact_names(db, doc_ids: list[str]) -> dict[str, str | None]:
    """`{doc_id: name}` of the contacts that exist."""
    return names_of(db, fields_by_id(db, ANALYSIS_COLLECTION, doc_ids, ["firstName", "lastName"]))


def recipients(db, doc_ids: list[str]) -> dict[str, dict]:
    """`{doc_id: {"name", "first_name", "email"}}` of the contacts that exist.

    `email` is the first non-empty of `EMAIL_FIELDS`, else `None`.
    """
    analysis = fields_by_id(db, ANALYSIS_COLLECTION, doc_ids, ["firstName", "lastName", *EMAIL_FIELDS])
    names = names_of(db, analysis)
    found = {}
    for doc_id, data in analysis.items():
        name = names[doc_id]
        first = (data.get("firstName") or "").strip() or (name.split()[0] if name else None)
        email = next((str(data[field]).strip() for field in EMAIL_FIELDS if str(data.get(field) or "").strip()), None)
        found[doc_id] = {"name": name, "first_name": first, "email": email}
    return found


# --- addresses -------------------------------------------------------------------


def clean_address(value: str | None) -> str | None:
    """One email address, trimmed and in lower case, or `None` when `value` is not one."""
    if not isinstance(value, str):  # a notebook can store a missing one as NaN
        return None
    address = value.strip().lower().removeprefix("mailto:").strip()
    return address if re.fullmatch(r"[^\s,;<>@\"]+@[^\s,;<>@\"]+", address) else None


def addresses(analysis: dict) -> set[str]:
    """Every address of one person: `EMAIL_FIELDS` and the tracker copy's."""
    tracker = analysis.get("tracker") or {}
    listed = [*(analysis.get(field) for field in EMAIL_FIELDS), *(tracker.get("emails") or [])]
    return {address for value in listed if (address := clean_address(value))}


def with_addresses(db, fields: tuple[str, ...] = ()) -> dict[str, dict]:
    """The contacts that have an address, `{doc_id: analysis}`, read with
    `fields` too. Three queries that return those contacts only, about a
    hundred, not the 30,000 of `analysis`."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    collection = db.collection(ANALYSIS_COLLECTION)
    filters = [FieldFilter(field, ">", "") for field in EMAIL_FIELDS]
    filters.append(FieldFilter("tracker_read_at", ">", datetime(1970, 1, 1, tzinfo=UTC)))
    found = {}
    for one in filters:
        for snapshot in collection.where(filter=one).select([*EMAIL_FIELDS, "tracker", *fields]).stream():
            found[snapshot.id] = snapshot.to_dict() or {}
    return {doc_id: data for doc_id, data in found.items() if addresses(data)}


def address_book(db) -> dict[str, set[str]]:
    """Every known address and the contacts who have it."""
    book: dict[str, set[str]] = {}
    for doc_id, data in with_addresses(db).items():
        for address in addresses(data):
            book.setdefault(address, set()).add(doc_id)
    return book


# --- next step, notes and company --------------------------------------------------

#: What `update_details` writes: free text, except `follow_up_on`, a local date.
DETAIL_FIELDS = ("next_step", "follow_up_on", "notes", "company")

#: The two details the tracker owns for a person who is in it.
TRACKER_FIELDS = ("next_step", "follow_up_on")


class InTracker(ValueError):
    """The person's next step and date are edited in the tracker Sheet."""

    def __init__(self, sheet_url: str | None):
        super().__init__("in_tracker")
        self.sheet_url = sheet_url


class AddressTaken(ValueError):
    """A contact already has the address."""

    def __init__(self, doc_ids: list[str]):
        super().__init__("address_taken")
        self.doc_ids = doc_ids


def follow_up(analysis: dict) -> dict:
    """What to do next and when: the tracker's for a person in it, else what
    was set here. `source` says which, `None` when there is neither."""
    tracker = analysis.get("tracker")
    if tracker:
        return {
            "next_step": tracker.get("next_step"), "follow_up_on": tracker.get("follow_up_on"), "source": "tracker",
            "status": tracker.get("status"), "read_at": analysis.get("tracker_read_at"), "sheet_url": tracker.get("sheet_url"),
        }
    step, day = analysis.get("next_step"), analysis.get("follow_up_on")
    return {
        "next_step": step, "follow_up_on": day, "source": "app" if step or day else None,
        "status": None, "read_at": None, "sheet_url": None,
    }


def clean_day(value: str | None) -> str | None:
    """`value` as `YYYY-MM-DD`, `None` when it is empty. Raises `ValueError` for anything else."""
    value = (value or "").strip()
    if value and date.fromisoformat(value).isoformat() != value:
        raise ValueError(value)
    return value or None


def clean_details(values: dict[str, str]) -> dict[str, str | None]:
    """`values` as they are stored, an empty one as `None`. Raises
    `ValueError` naming the field that is unknown or holds a bad date."""
    update = {}
    for name, value in values.items():
        if name not in DETAIL_FIELDS:
            raise ValueError(name)
        try:
            update[name] = clean_day(value) if name == "follow_up_on" else (value or "").strip() or None
        except ValueError:
            raise ValueError(name) from None
    return update


def update_details(db, doc_id: str, values: dict[str, str]) -> dict | None:
    """Write some of `DETAIL_FIELDS`; `""` clears one. Returns what was
    written, or `None` when there is no such contact. Raises `ValueError`
    (`clean_details`), or `InTracker` for a step or a date the tracker owns,
    before any write."""
    update = clean_details(values)
    reference = db.collection(ANALYSIS_COLLECTION).document(doc_id)
    snapshot = reference.get()
    if not snapshot.exists:
        return None
    tracker = (snapshot.to_dict() or {}).get("tracker")
    if tracker and any(name in update for name in TRACKER_FIELDS):
        raise InTracker(tracker.get("sheet_url"))
    reference.set(update, merge=True)
    return update


def add_person(
    db, *, name: str, email: str, stage: str, company: str = "", classification: dict[str, str] | None = None,
    details: dict[str, str] | None = None, now: datetime,
) -> str:
    """Create a contact who is not on LinkedIn and return their id,
    `email.<name>-<5 characters>`. The only place a contact is created by
    hand. `stage` and `classification` count as set by hand. Raises
    `ValueError` naming a bad field, or `AddressTaken`, before any write."""
    first, _, last = " ".join(name.split()).partition(" ")
    address = clean_address(email)
    if not first:
        raise ValueError("name")
    if address is None:
        raise ValueError("email")
    values = {**(classification or {}), "pipeline_stage": stage}
    check_fields(values)
    extra = clean_details({"company": company, **(details or {})})
    taken = address_book(db).get(address)
    if taken:
        raise AddressTaken(sorted(taken))

    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-") or "person"
    doc_id = f"{EMAIL_ID_PREFIX}{slug}-{secrets.token_hex(3)[:5]}"
    db.collection(ANALYSIS_COLLECTION).document(doc_id).create(
        {"firstName": first, "lastName": last, "email1": address, **extra}
    )
    update_fields(db, doc_id, values, now)
    return doc_id


# --- fields a person sets ------------------------------------------------------

#: The `pipeline_reason` of a stage a person set.
HAND_REASON = "set by hand"


def field_values() -> dict[str, tuple[str, ...]]:
    """The fields a person may set and the values each takes, in the
    classifiers' own vocabulary; handling `none` lifts a hold."""
    from typing import get_args

    import pipeline
    import profiles
    from functions import HANDLING_HOLDS

    return {
        "handling": ("none", *sorted(HANDLING_HOLDS)),
        "industry": get_args(profiles.Industry),
        "function": get_args(profiles.Function),
        "seniority": get_args(profiles.Seniority),
        "pipeline_stage": get_args(pipeline.Stage),
    }


def check_fields(values: dict[str, str]) -> None:
    """Raises `ValueError` naming the first field or value outside `field_values`."""
    allowed = field_values()
    for name, value in values.items():
        if name not in allowed or value not in allowed[name]:
            raise ValueError(name)


def update_fields(db, doc_id: str, values: dict[str, str], now: datetime) -> dict | None:
    """Write `values` (field -> value) to `analysis/{doc_id}` as a person
    setting them by hand -- the contacts webapp's dropdowns and the
    `update_contact` tool -- in one merge onto the existing document.

    - `handling`: `none` clears it; a hold also cancels the contact's
      `pending` and `approved` queue items.
    - Every other field joins `hand_set` (with `hand_set_at`), so the
      classifiers keep it. A stage also gets `pipeline_reason`
      `HAND_REASON`, `pipeline_classified_at` and, when the contact has
      written, `pipeline_message_id` of their newest message or email, so it
      holds until a newer one.

    Returns `{"update": <fields written>, "cancelled": <items>}`, or `None`
    when there is no such contact (nothing is created). Raises `ValueError`
    naming the first field or value outside `field_values`, before any
    write.
    """
    from google.cloud import firestore

    check_fields(values)
    reference = db.collection(ANALYSIS_COLLECTION).document(doc_id)
    snapshot = reference.get()
    if not snapshot.exists:
        return None

    ordered = {name: values[name] for name in field_values() if name in values}
    update: dict = {}
    if "handling" in ordered:
        update["handling"] = None if ordered["handling"] == "none" else ordered["handling"]
    by_hand = [name for name in ordered if name != "handling"]
    if by_hand:
        stored = (snapshot.to_dict() or {}).get("hand_set")
        hand_set = [name for name in stored if isinstance(name, str)] if isinstance(stored, list) else []
        hand_set += [name for name in by_hand if name not in hand_set]
        update |= {name: ordered[name] for name in by_hand}
        update |= {"hand_set": hand_set, "hand_set_at": firestore.SERVER_TIMESTAMP}
    if "pipeline_stage" in ordered:
        import pipeline

        update |= {"pipeline_reason": HAND_REASON, "pipeline_classified_at": firestore.SERVER_TIMESTAMP}
        newest = (pipeline.load_transcripts(db, [doc_id]).get(doc_id) or {}).get("newest_inbound_id")
        if newest:
            update["pipeline_message_id"] = newest
    reference.set(update, merge=True)
    hold = update.get("handling")
    cancelled = queue.cancel_for_contact(db, doc_id, f"handling set to {hold}", now) if hold else 0
    return {"update": update, "cancelled": cancelled}
