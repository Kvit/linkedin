"""Copies of the user's emails, in `communications`.

The user's rules for Gmail (2026-12-28): only the user sends email, only a
Claude session drafts, and no other app touches Gmail. So nothing here
connects to Gmail. A Claude session asks `people` whose mail to read, reads it
with its own connector, and hands the emails to `store`.

Whose mail: contacts at stage `lead`, with a follow-up date, or in the
tracker. The user's own address on a contact is never searched and owns no
email, since it is in all of them.

An email belongs to every contact whose address is in it (`contact_doc_ids`);
`from_doc_ids` are those who own the sender's address. Both are worked out
again (`retag`) when an address changes, and an email that then belongs to
nobody is deleted: the user approved copies of those people's mail only.
"""

import hashlib
import itertools
from datetime import UTC, datetime
from email.utils import parseaddr

from pydantic import AwareDatetime, BaseModel

from lib.email_text import cut_quoted, unwrap
from linkedinmcp import contacts, queue
from linkedinmcp.contacts import COMMUNICATIONS_COLLECTION

#: Writes in one Firestore batch, which takes 500 at most.
_BATCH = 400


class Message(BaseModel):
    """One email, as Gmail's `get_thread` shows it."""

    id: str
    thread_id: str
    date: AwareDatetime
    sender: str
    sender_name: str | None = None
    to: list[str] = []
    cc: list[str] = []
    bcc: list[str] = []
    subject: str = ""
    text: str = ""
    url: str | None = None


def document_id(gmail_id: str) -> str:
    """The id of an email's copy: the same email is always the same document."""
    return f"mail.{hashlib.sha256(gmail_id.encode()).hexdigest()[:32]}"


def _mailbox(value: str) -> str:
    address = contacts.clean_address(value)
    if address is None:
        raise ValueError("mailbox")
    return address


def _in_scope(db) -> dict[str, dict]:
    """The `analysis` documents of the people whose mail may be read."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    collection = db.collection(contacts.ANALYSIS_COLLECTION)
    fields = [*contacts.EMAIL_FIELDS, "tracker", "firstName", "lastName", "email_copied", "addresses_added_at"]
    found = {}
    for one in (
        FieldFilter("pipeline_stage", "==", "lead"),
        FieldFilter("follow_up_on", ">", ""),
        FieldFilter("tracker_read_at", ">", datetime(1970, 1, 1, tzinfo=UTC)),
    ):
        for snapshot in collection.where(filter=one).select(fields).stream():
            found[snapshot.id] = snapshot.to_dict() or {}
    return found


def copied_through(analysis: dict) -> datetime | None:
    """The time up to which a person's mail was copied. `None` when it never
    was, when they have an address that was not searched then, or when they got
    one since: a copy deleted with an earlier address is not here any more."""
    copied = analysis.get("email_copied") or {}
    through, added = copied.get("through"), analysis.get("addresses_added_at")
    searched = {*(copied.get("addresses") or []), copied.get("mailbox")}
    if through is None or (added is not None and through <= added) or not contacts.addresses(analysis) <= searched:
        return None
    return through


def added_addresses(before: dict, update: dict, now: datetime) -> dict:
    """`{"addresses_added_at": now}` when `update` gives the person an address
    they did not have, else `{}`. It makes their whole mail be read again."""
    return {"addresses_added_at": now} if contacts.addresses({**before, **update}) - contacts.addresses(before) else {}


def people(db, *, mailbox: str) -> dict:
    """Whose mail to read in `mailbox`, by name.

    `people`: `doc_id`, `name`, `addresses` and `copied_through`, the time up
    to which their mail was copied; `None` when it never was, or when they have
    an address since then. `without_address` and `own_address` are the names of
    those who have no address, or have the mailbox's. Raises `ValueError` for a
    mailbox that is not an address.
    """
    own = _mailbox(mailbox)
    scope = _in_scope(db)
    names = contacts.names_of(db, scope)
    rows, without, holds_own = [], [], []
    for doc_id, data in scope.items():
        name = names[doc_id] or doc_id
        held = contacts.addresses(data)
        if own in held:
            holds_own.append(name)
        elif not held:
            without.append(name)
        if searched := held - {own}:
            rows.append({
                "doc_id": doc_id, "name": name, "addresses": sorted(searched), "copied_through": copied_through(data),
            })
    rows.sort(key=lambda row: (row["name"].lower(), row["doc_id"]))
    return {"people": rows, "without_address": sorted(without), "own_address": sorted(holds_own)}


def _owners(book: dict[str, set[str]], listed, own: str) -> list[str]:
    """The contacts who have one of the `listed` addresses, the mailbox's left out."""
    return sorted(set().union(*(book.get(address, set()) for address in listed if address != own)))


def _address(value: str) -> str | None:
    """One address, also when it is written as `Ann Lee <ann@x.com>`."""
    return contacts.clean_address(value) or contacts.clean_address(parseaddr(value)[1])


def store(db, messages: list[Message], *, mailbox: str, finished: list[str], through: datetime, now: datetime) -> dict:
    """Store the copies, then mark the people in `finished` as copied up to
    `through`, never later than `now`.

    An email without a readable sender, or in which nobody in scope takes
    part, is refused. The quoted part is cut again, whatever the session left
    in. An email copied before is written over.

    Returns `stored` (new copies), `already_stored`, `refused` (`id`,
    `reason`), `wrote` (who has a new email from them, `doc_id` and `name`),
    `open_queue` (those of them with a LinkedIn message still queued, which
    stays queued) and `not_marked` (people in `finished` who are not in scope).
    Raises `ValueError` for a mailbox that is not an address.
    """
    own = _mailbox(mailbox)
    scope = _in_scope(db)
    searched = {doc_id: contacts.addresses(data) - {own} for doc_id, data in scope.items()}
    readable = set().union(*searched.values())
    book = contacts.address_book(db)
    collection = db.collection(COMMUNICATIONS_COLLECTION)

    refused, documents = [], {}
    for message in messages:
        sender = _address(message.sender)
        if sender is None:
            refused.append({"id": message.id, "reason": "no_sender"})
            continue
        listed = {sender, *(address for value in (*message.to, *message.cc, *message.bcc) if (address := _address(value)))}
        if not listed & readable:
            refused.append({"id": message.id, "reason": "nobody_in_scope"})
            continue
        text, trimmed = cut_quoted(message.text, message.subject)
        documents[document_id(message.id)] = {
            "channel": "email",
            "contact_doc_ids": _owners(book, listed, own),
            "from_doc_ids": _owners(book, [sender], own),
            "from_name": " ".join((message.sender_name or "").split()),
            "from_address": sender,
            "addresses": sorted(listed),
            "is_sender": int(sender == own),
            "timestamp": message.date.astimezone(UTC),
            "subject": " ".join(message.subject.split()),
            "text": unwrap(text),
            "trimmed": trimmed,
            "chat_id": message.thread_id,
            "url": message.url,
            "mailbox": own,
            "copied_at": now,
        }

    senders = {doc_id for body in documents.values() for doc_id in body["from_doc_ids"]}
    names = contacts.contact_names(db, sorted(senders))
    for body in documents.values():
        # A name that is an address would carry it into the conversation Claude reads.
        if not body["from_name"] or "@" in body["from_name"]:
            owner = next((names[doc_id] for doc_id in body["from_doc_ids"] if names.get(doc_id)), None)
            body["from_name"] = owner or "another person"

    references = [collection.document(copy_id) for copy_id in documents]
    known = {snapshot.id for snapshot in db.get_all(references, field_paths=["channel"]) if snapshot.exists} if references else set()
    _write(db, [(collection.document(copy_id), body) for copy_id, body in documents.items()])

    analysis = db.collection(contacts.ANALYSIS_COLLECTION)
    until = min(through, now)
    _write(db, [
        (analysis.document(doc_id), {"email_copied": {"through": until, "addresses": sorted(searched[doc_id]), "mailbox": own}})
        for doc_id in dict.fromkeys(finished) if doc_id in scope
    ], merge=True)

    wrote = sorted({
        doc_id for copy_id, body in documents.items() if copy_id not in known for doc_id in body["from_doc_ids"]
    })
    waiting = queue.open_contact_ids(db) if wrote else set()
    return {
        "stored": len(documents) - len(known),
        "already_stored": len(known),
        "refused": refused,
        "wrote": [{"doc_id": doc_id, "name": names.get(doc_id)} for doc_id in wrote],
        "open_queue": [doc_id for doc_id in wrote if doc_id in waiting],
        "not_marked": [doc_id for doc_id in dict.fromkeys(finished) if doc_id not in scope],
    }


def _write(db, writes: list[tuple], *, merge: bool = False) -> None:
    """`(reference, body)` pairs in batches; a `None` body deletes the document."""
    for chunk in itertools.batched(writes, _BATCH):
        batch = db.batch()
        for reference, body in chunk:
            if body is None:
                batch.delete(reference)
            else:
                batch.set(reference, body, merge=merge)
        batch.commit()


def retag(db, changed: set[str], book: dict[str, set[str]] | None = None, *, dry_run: bool = False) -> int:
    """Work out again whose emails those are that hold a `changed` address,
    and delete the ones that belong to nobody. Returns how many that is; with
    `dry_run`, for the addresses in `book`, and nothing is written."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    collection = db.collection(COMMUNICATIONS_COLLECTION)
    found = {}
    for address in changed:
        query = collection.where(filter=FieldFilter("addresses", "array_contains", address))
        for snapshot in query.select(["addresses", "from_address", "mailbox"]).stream():
            found[snapshot.id] = snapshot.to_dict() or {}
    if not found:
        return 0
    book = contacts.address_book(db) if book is None else book
    writes = []
    for copy_id, body in found.items():
        own = body.get("mailbox") or ""
        owners = _owners(book, body["addresses"], own)
        update = {"contact_doc_ids": owners, "from_doc_ids": _owners(book, [body["from_address"]], own)}
        writes.append((collection.document(copy_id), update if owners else None))
    if not dry_run:
        _write(db, writes, merge=True)
    return sum(body is None for _reference, body in writes)


def set_addresses(db, doc_id: str, email1: str, email2: str, *, now: datetime) -> dict | None:
    """Store the contact's two addresses, `""` for none, and give the stored
    emails to their people again. Returns what was written, or `None` when
    there is no such contact. Raises `ValueError` naming a bad field."""
    update = {}
    for field, value in zip(contacts.EMAIL_FIELDS, (email1, email2), strict=True):
        update[field] = contacts.clean_address(value)
        if update[field] is None and (value or "").strip():
            raise ValueError(field)
    reference = db.collection(contacts.ANALYSIS_COLLECTION).document(doc_id)
    snapshot = reference.get()
    if not snapshot.exists:
        return None
    before = snapshot.to_dict() or {}
    reference.set({**update, **added_addresses(before, update, now)}, merge=True)
    retag(db, contacts.addresses(before) ^ contacts.addresses({**before, **update}))
    return update
