"""The user's tracker Sheet, copied onto the people in it.

The service cannot open a Claude Sheet. A Claude session reads it and hands
over one `Entry` per person; `read` finds each person and stores the copy in
`analysis.tracker`. Nothing here writes to the Sheet, creates a contact, or
changes a stage or a handling. The next step and the date of a person in the
tracker are edited there (`contacts.follow_up`, `contacts.InTracker`).
"""

import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import quote, unquote

from pydantic import BaseModel

from linkedinmcp import contacts, emails

_FIELDS = [
    *contacts.EMAIL_FIELDS, "firstName", "lastName", "company", "pipeline_stage", "handling", "last_sent_date",
    "last_reply_date", "tracker",
]


class Entry(BaseModel):
    """One person of the tracker. A row that names several people is several entries."""

    name: str
    company: str | None = None
    doc_id: str | None = None
    profile_url: str | None = None
    status: str | None = None
    next_step: str | None = None
    follow_up_on: str | None = None
    emails: list[str] = []


def _profile_ids(url: str | None) -> list[str]:
    """The ids a LinkedIn profile link can be stored under: as written, decoded, in lower case."""
    found = re.search(r"/in/([^/?#\s]+)", url or "")
    if not found:
        return []
    plain = unquote(found[1])
    low = quote(plain.lower()).lower()
    return [doc_id for doc_id in dict.fromkeys((found[1], plain, plain.lower(), low)) if _usable(doc_id)]


def _usable(doc_id: str) -> bool:
    """Whether Firestore can hold a document with this id."""
    return bool(doc_id.strip(".")) and "/" not in doc_id and not doc_id.startswith("__")


def _same_sheet(one: str | None, other: str) -> bool:
    return re.split(r"[?#]", one or "")[0].rstrip("/") == re.split(r"[?#]", other)[0].rstrip("/")


def _in_tracker(db) -> dict[str, dict]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    since = FieldFilter("tracker_read_at", ">", datetime(1970, 1, 1, tzinfo=UTC))
    query = db.collection(contacts.ANALYSIS_COLLECTION).where(filter=since).select(_FIELDS)
    return {snapshot.id: snapshot.to_dict() or {} for snapshot in query.stream()}


def read(db, entries: list[Entry], *, sheet_url: str, complete: bool, dry_run: bool, now: datetime) -> dict:
    """Match each entry to a person and, unless `dry_run`, store the copy.

    A person is found by `doc_id` (a match the user confirmed), then by
    profile link, then by address. An address never replaces a filled
    `email1` or `email2`, and a filled `company` stays.

    `complete` says that `entries` is the whole tracker: people of this Sheet
    who are not in it lose the copy, and their step and date are edited in the
    app again. Someone in `conflicts` keeps theirs.

    Returns, entries counted from 1: `matched` (with `message_after_follow_up`,
    a LinkedIn message later than the date, and `old_address_kept`, the contact
    still has an address that was in the Sheet and is not any more),
    `unmatched`, `conflicts`
    (`reason`: `no_such_contact`, `two_people`, `same_person_twice`,
    `bad_date`, `bad_address`), `released`, `emails_deleted` (stored emails that
    belong to nobody once these addresses are in), `stored` and `dry_run`. No address
    is in it. Raises `ValueError` for a `complete` read of nothing, or no Sheet.
    """
    if complete and not entries:
        raise ValueError("entries")
    if not sheet_url.strip():
        raise ValueError("sheet_url")

    book = contacts.address_book(db)
    held = [{address for value in entry.emails if (address := contacts.clean_address(value))} for entry in entries]
    wanted = {doc_id for entry in entries for doc_id in (entry.doc_id, *_profile_ids(entry.profile_url)) if doc_id}
    wanted |= {doc_id for addresses in held for address in addresses for doc_id in book.get(address, ())}
    known = contacts.fields_by_id(db, contacts.ANALYSIS_COLLECTION, sorted(filter(_usable, wanted)), _FIELDS)

    found: list[tuple[list[str], str]] = []  # who each entry may be, and by what
    kept: set[str] = set()  # in the tracker, so never released
    for entry, addresses in zip(entries, held, strict=True):
        owners = sorted({doc_id for address in addresses for doc_id in book.get(address, ())})
        linked = next((doc_id for doc_id in _profile_ids(entry.profile_url) if doc_id in known), None)
        if entry.doc_id:
            found.append(([entry.doc_id] if entry.doc_id in known else [], "doc_id"))
            if entry.doc_id not in known:
                kept.update(filter(None, [linked, *owners]))
        elif linked:
            found.append((sorted({linked, *owners}), "profile"))
        else:
            found.append((owners, "address"))
    times = Counter(people[0] for people, _by in found if len(people) == 1)

    names = contacts.names_of(db, known)
    matched, unmatched, conflicts, writes = [], [], [], []
    for number, (entry, addresses, (people, by)) in enumerate(zip(entries, held, found, strict=True), 1):
        kept.update(people)
        reason, day = None, None
        try:
            day = contacts.clean_day(entry.follow_up_on)
        except ValueError:
            reason = "bad_date"
        if any((value or "").strip() and contacts.clean_address(value) is None for value in entry.emails):
            reason = "bad_address"
        if entry.doc_id and not people:
            reason = "no_such_contact"
        elif len(people) > 1:
            reason = "two_people"
        elif people and times[people[0]] > 1:
            reason = "same_person_twice"
        if reason:
            conflicts.append({"entry": number, "name": entry.name, "reason": reason, "doc_ids": people})
            continue
        if not people:
            unmatched.append({"entry": number, "name": entry.name, "company": entry.company, "has_address": bool(addresses)})
            continue

        doc_id, data = people[0], known[people[0]]
        listed = list(dict.fromkeys(filter(None, map(contacts.clean_address, entry.emails))))
        stored = {contacts.clean_address(data.get(field)) for field in contacts.EMAIL_FIELDS}
        gone = stored & {*((data.get("tracker") or {}).get("emails") or [])} - {*listed}
        last = max((data[field] for field in ("last_sent_date", "last_reply_date") if data.get(field)), default=None)
        matched.append({
            "entry": number, "name": entry.name, "doc_id": doc_id, "contact": names[doc_id], "by": by,
            "stage": data.get("pipeline_stage"), "handling": data.get("handling"), "status": entry.status,
            "follow_up_on": day, "message_after_follow_up": bool(day and last and last.date().isoformat() > day),
            "old_address_kept": bool(listed and gone),
        })
        update = {"tracker_read_at": now, "tracker": {
            "sheet_url": sheet_url.strip(), "company": entry.company, "status": entry.status,
            "next_step": entry.next_step, "follow_up_on": day,
            "emails": listed,
        }}
        spare = [address for address in listed if address not in stored]
        for field in contacts.EMAIL_FIELDS:
            if not data.get(field) and spare:
                update[field] = spare.pop(0)
        if entry.company and not data.get("company"):
            update["company"] = entry.company
        writes.append((doc_id, data, {**update, **emails.added_addresses(data, update, now)}))

    released = []
    if complete:
        for doc_id, data in _in_tracker(db).items():
            if doc_id not in kept and _same_sheet((data.get("tracker") or {}).get("sheet_url"), sheet_url):
                released.append(doc_id)
                writes.append((doc_id, data, {"tracker": None, "tracker_read_at": None}))
        left = contacts.contact_names(db, released)
        released = [{"doc_id": doc_id, "name": left[doc_id]} for doc_id in released]

    changed = set()
    for doc_id, data, update in writes:
        before, after = contacts.addresses(data), contacts.addresses({**data, **update})
        changed |= before ^ after
        for address in before - after:
            book.get(address, set()).discard(doc_id)
        for address in after - before:
            book.setdefault(address, set()).add(doc_id)
        if not dry_run:
            db.collection(contacts.ANALYSIS_COLLECTION).document(doc_id).set(update, merge=True)
    deleted = emails.retag(db, changed, book if dry_run else None, dry_run=dry_run)
    return {
        "dry_run": dry_run, "stored": 0 if dry_run else len(matched), "matched": matched, "unmatched": unmatched,
        "conflicts": conflicts, "released": released, "emails_deleted": deleted,
    }
