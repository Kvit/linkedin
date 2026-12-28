"""The Contact screen: one person whole. Their conversation on every channel,
what to do next, their company and addresses, and the five dropdowns that
classify them.

Everything shown comes from `linkedinmcp.contacts`, whose readers build
explicit whitelists and give every contact date as an ISO string in the
service's time zone. Two things are read from `analysis/{doc_id}` itself: the
email addresses, shown here behind the Google sign-in and nowhere else (the
user's decision of 2026-12-28), and how far their email was copied. Phone
numbers never reach a page. `conversation` imports `pipeline` (about 0.8 s,
once per process). `clients.firestore_client` is called through its module,
so a test can replace it.

The headline comes from the frame, not from `get_contact`: that reader
reads only `extracted.occupation`, which LinkedIn Helper documents lack
(see `projection`'s docstring), so the Contact screen shows what the list
shows. The connection date is read from `fetch_queue` each time, as the
service's `contact_report` reads it, else taken from the frame, which also
holds LinkedIn Helper's date.

Every write goes to `analysis/{doc_id}` at once, always with `merge=True`
and only when the document exists: it holds the only copy of some
contacts' names and emails, and a contact is never created here. The
dropdowns' values are the classifiers' own vocabulary: `profiles.Industry`,
`Function` and `Seniority`, `pipeline.Stage`, and for handling `none` plus
`functions.HANDLING_HOLDS`.

- The write is `linkedinmcp.contacts.update_fields`, which the service's
  `update_contact` tool runs too. Handling `exclude` or `manual` also
  cancels the contact's `pending` and `approved` queue items, and the page
  says how many; `none` clears it.
- Industry, function, seniority and stage add their field name to
  `hand_set` and set `hand_set_at`, so the classifiers leave the value
  alone (`profiles.without_hand_set`, `pipeline.plan_pipeline`). A stage
  also gets `pipeline_reason` "set by hand", `pipeline_classified_at` and,
  when the contact has written to us, `pipeline_message_id` of their newest
  readable message, so it holds until a newer reply, as a classified stage
  does.
- Release takes a field name out of `hand_set` without changing the value,
  so the classifiers may change it again.
- The next step, its date and the notes are `contacts.update_details`; Done
  clears the first two. For a person in the tracker Sheet the first two are
  the tracker's: the page shows them and refuses to change them.
- The addresses are `emails.set_addresses`, which also gives the stored
  emails to their people again and deletes those that belong to nobody.
- Dismiss stores the id of their newest message as `reply_dismissed_id`:
  Need my answer leaves them out until they write again. Undo clears it.
- A call or a meeting is added to `communications` and can be removed; an
  email cannot.

After a write the frame row is patched, so the list and the Home counts
show it at once, and the page reloads with a notice.

The message box above the conversation posts to `compose.py`, which
renders this screen again through `render_contact` when a Send or an
Approve is refused, so the text stays in the box. A contact who is not on
LinkedIn has no message box.
"""

import re
import secrets
from datetime import date
from typing import Annotated, get_args
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from google.cloud import firestore

import functions
import pipeline
import profiles
from lib.contacts import on_linkedin
from linkedinmcp import clients, clock, contacts as reads, emails, queue
from webapp import projection, render

router = APIRouter()

ANALYSIS_COLLECTION = "analysis"
FETCH_COLLECTION = "fetch_queue"

#: The dropdowns, in page order: the `analysis` field, its label, and the
#: values it offers.
CHOICES: dict[str, tuple[str, tuple[str, ...]]] = {
    "handling": ("Handling", (projection.NONE, *sorted(functions.HANDLING_HOLDS))),
    "industry": ("Industry", get_args(profiles.Industry)),
    "function": ("Function", get_args(profiles.Function)),
    "seniority": ("Seniority", get_args(profiles.Seniority)),
    "pipeline_stage": ("Stage", get_args(pipeline.Stage)),
}


def _hand_set(stored: dict) -> list[str]:
    """The field names a person set by hand, as stored."""
    value = stored.get("hand_set")
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def _existing(db, doc_id: str):
    """The contact's `analysis` reference and its stored fields; 404 when
    there is no such document, so nothing is ever created."""
    reference = db.collection(ANALYSIS_COLLECTION).document(doc_id)
    snapshot = reference.get()
    if not snapshot.exists:
        raise HTTPException(status_code=404, detail="No such contact.")
    return reference, snapshot.to_dict() or {}


def _back(doc_id: str, **notice) -> RedirectResponse:
    """Back to the Contact screen, carrying what the write did."""
    return RedirectResponse(f"/contacts/{quote(doc_id, safe='')}?{urlencode(notice)}", status_code=303)


#: What the Contact screen says about the sync a send started (`compose.py`).
SYNC_NOTES = {
    "started": "Sync Messages started: the message is stored when it finishes, as Home shows.",
    "busy": "A run is already going on Home: press Sync Messages when it ends, to store the message.",
    "failed": "Sync Messages could not be started, as Home shows: press it there to store the message.",
}


#: The lines the forms below leave, by the code in their redirect's `note`.
NOTES = {
    "details": "Follow-up and notes saved.",
    "done": "Done: the follow-up note is cleared.",
    "identity": "Company and addresses saved.",
    "logged": "Added to the conversation.",
    "removed": "Removed from the conversation.",
    "in_tracker": "Not saved: the follow-up note of this person is edited in the tracker Sheet.",
    "note_too_long": f"Not saved: a follow-up note has up to {reads.NOTE_MAX} characters.",
    "bad_address": "Not saved: that is not one email address.",
    "log_channel": "Not added: choose a call or a meeting.",
    "log_date": "Not added: the date is not a date, or it is after today.",
    "log_note": "Not added: write a note about the call or meeting.",
    "not_removed": "Not removed: it is not a call or a meeting of this contact.",
    "dismissed": "Dismissed: off Need my answer until they write again.",
    "undismissed": "Back on Need my answer.",
}


def _notice(params) -> str:
    """The line a write leaves on the reloaded page, read from its redirect."""
    if (note := params.get("note")) in NOTES:
        return NOTES[note]
    if re.fullmatch(r"\d{2}:\d{2}", params.get("sent", "")):
        return f"Sent at {params['sent']}. {SYNC_NOTES.get(params.get('sync'), '')}".strip()
    if re.fullmatch(r"\d{2}:\d{2}", params.get("approved", "")):
        return f"Approved at {params['approved']}. It waits in the queue: nothing was sent."
    if (name := params.get("saved")) in CHOICES:
        cancelled = params.get("cancelled", "")
        return f"{CHOICES[name][0]} saved." + (f" Queued messages cancelled: {cancelled}." if cancelled.isdigit() else "")
    if (name := params.get("released")) in CHOICES:
        return f"{CHOICES[name][0]} released: the classifiers may change it again."
    return ""


def unsynced_sends(db, doc_id: str) -> list[dict]:
    """The messages sent from the message box that the sync has not stored
    yet, oldest first: the contact's `manual` queue items that are `sent`
    with a `message_id` not in `messages`, or still `sending` or `unknown`."""
    items = [
        item for item in queue.items_for_contact(db, doc_id)
        if item.get("kind") == queue.MANUAL and item.get("status") in (queue.SENT, queue.SENDING, queue.UNKNOWN)
    ]
    if not items:
        return []
    stored = {document.id for document in pipeline.load_messages(db.collection(pipeline.MESSAGES_COLLECTION), [doc_id])}
    return [item for item in reversed(items) if item.get("status") != queue.SENT or item.get("message_id") not in stored]


#: The channels, in the order of the filter buttons, with their names on the page.
CHANNELS = {"linkedin": "LinkedIn", "email": "Email", "call": "Call", "meeting": "Meeting"}


def conversation_context(db, doc_id: str, tz: str) -> dict:
    """What `_thread.html` shows: `entries`, every message, email, call and
    meeting, oldest first, each with its `day` in `tz`; `channels`, the count
    of each channel in button order; `sides`; and the unsynced sends."""
    conversation = reads.conversation(db, doc_id)
    entries = [
        entry | {"day": entry["timestamp"].astimezone(ZoneInfo(tz)).date()}
        for entry in (conversation["entries"] if conversation else [])
    ]
    counts = conversation["channels"] if conversation else {}
    return {
        "conversation": conversation, "entries": entries, "sides": [entry["side"] for entry in entries],
        "channels": [
            {"name": name, "label": label, "count": counts[name]} for name, label in CHANNELS.items() if name in counts
        ],
        "channel_names": CHANNELS, "unsynced": unsynced_sends(db, doc_id),
    }


@router.get("/contacts/{doc_id}")
def contact_screen(request: Request, doc_id: str):
    return render_contact(request, doc_id, notice=_notice(request.query_params))


def render_contact(request: Request, doc_id: str, *, notice: str = "", compose: dict | None = None):
    """The Contact screen. `compose` is the message box's state after a
    refused Send or Approve: its `text`, and `refusal` (reason and
    sentence), `warnings` or the `open_item` in the way, and the `action`
    pressed (`send` or `approve`). Every render carries a new `token`, so
    each form sends or approves at most one message."""
    db = clients.firestore_client()
    contact = reads.get_contact(db, request.app.state.outreach, doc_id, full=True)
    if contact is None:
        raise HTTPException(status_code=404, detail="No such contact.")
    _, stored = _existing(db, doc_id)
    own = {field: stored.get(field) or "" for field in reads.EMAIL_FIELDS}
    addresses = reads.addresses(stored)
    tz = request.app.state.outreach.tz
    listed = projection.contact_row(request.app.state.contacts.frame, doc_id)
    if listed is not None and listed["headline"]:
        contact["headline"] = listed["headline"]
    fetch = db.collection(FETCH_COLLECTION).document(doc_id).get()
    connected_at = (fetch.to_dict() or {}).get("connected_at") if fetch.exists else None
    if connected_at is None and listed is not None:
        connected_at = listed["connected_at"]
    current = {
        "handling": (contact.get("handling") or "").strip().lower() or projection.NONE,
        "industry": contact.get("industry") or projection.NONE,
        "function": contact.get("function") or projection.NONE,
        "seniority": contact.get("seniority") or projection.NONE,
        "pipeline_stage": contact.get("stage") or projection.NONE,
    }
    by_hand = set(listed["hand_set"] or ()) if listed is not None else set()
    fields = [
        {"name": name, "label": label, "options": options, "current": current[name], "by_hand": name in by_hand}
        for name, (label, options) in CHOICES.items()
    ]
    return render.templates.TemplateResponse(
        request, "contact.html",
        render.page_context(
            request, contact=contact, **conversation_context(db, doc_id, tz),
            follow_up=reads.follow_up(stored), note_max=reads.NOTE_MAX, own_addresses=own, on_linkedin=on_linkedin(doc_id),
            tracker_addresses=sorted(addresses - {reads.clean_address(value) for value in own.values()}),
            has_address=bool(addresses), copied_through=emails.copied_through(stored),
            today=clock.utcnow().astimezone(ZoneInfo(tz)).date().isoformat(),
            connected_at=connected_at, fields=fields, notice=notice, listed=listed,
            compose={"text": "", "refusal": None, "warnings": [], "open_item": None, "action": "send",
                     "approve_url": f"/contacts/{quote(doc_id, safe='')}/approve", **(compose or {}),
                     "token": secrets.token_urlsafe(16)},
            max_chars=request.app.state.outreach.message_max_chars,
        ),
    )


@router.post("/contacts/{doc_id}/field")
def set_field(request: Request, doc_id: str, name: Annotated[str, Form()], value: Annotated[str, Form()]):
    """One dropdown's write. A field or value outside `CHOICES` is 400 and
    writes nothing."""
    if name not in CHOICES or value not in CHOICES[name][1]:
        raise HTTPException(status_code=400, detail="That field does not take that value.")
    written = reads.update_fields(clients.firestore_client(), doc_id, {name: value}, clock.utcnow())
    if written is None:
        raise HTTPException(status_code=404, detail="No such contact.")
    update = written["update"]
    request.app.state.contacts.patch(
        doc_id,
        **{key: item for key, item in update.items() if key in projection.SCHEMA and item is not firestore.SERVER_TIMESTAMP},
    )
    if update.get("handling"):
        return _back(doc_id, saved=name, cancelled=written["cancelled"])
    return _back(doc_id, saved=name)


@router.post("/contacts/{doc_id}/release")
def release_field(request: Request, doc_id: str, name: Annotated[str, Form()]):
    """Take `name` out of `hand_set`, leaving its value as it is."""
    if name not in CHOICES or name == "handling":
        raise HTTPException(status_code=400, detail="Only a classification or a stage is set by hand.")
    db = clients.firestore_client()
    reference, stored = _existing(db, doc_id)
    hand_set = [field for field in _hand_set(stored) if field != name]
    reference.set({"hand_set": hand_set, "hand_set_at": firestore.SERVER_TIMESTAMP}, merge=True)
    request.app.state.contacts.patch(doc_id, hand_set=hand_set)
    return _back(doc_id, released=name)


def _set_dismissed(request: Request, doc_id: str, message_id: str | None) -> None:
    reference, _ = _existing(clients.firestore_client(), doc_id)
    reference.set({"reply_dismissed_id": message_id}, merge=True)
    request.app.state.contacts.patch(doc_id, reply_dismissed_id=message_id)


@router.post("/contacts/{doc_id}/dismiss")
def dismiss(request: Request, doc_id: str, message_id: Annotated[str, Form(min_length=1)], to: Annotated[str, Form()] = ""):
    """Take the contact off Need my answer until they write again.
    `message_id` is their newest message on the page pressed, so one that
    arrived since keeps them on the list. The list's button comes back to the
    list."""
    _set_dismissed(request, doc_id, message_id)
    return RedirectResponse(render.back_to(request), status_code=303) if to == "list" else _back(doc_id, note="dismissed")


@router.post("/contacts/{doc_id}/undismiss")
def undismiss(request: Request, doc_id: str):
    """Take a dismissal back."""
    _set_dismissed(request, doc_id, None)
    return _back(doc_id, note="undismissed")


async def _posted(request: Request) -> dict[str, str]:
    """The form as posted: an empty field is there, a missing one is not.
    `Form` cannot tell them apart, and here one clears and the other keeps."""
    return {name: value for name, value in (await request.form()).items() if isinstance(value, str)}


Posted = Annotated[dict[str, str], Depends(_posted)]


def _save_details(request: Request, doc_id: str, values: dict[str, str], note: str) -> RedirectResponse:
    try:
        written = reads.update_details(clients.firestore_client(), doc_id, values)
    except reads.InTracker:
        return _back(doc_id, note="in_tracker")
    except ValueError:
        return _back(doc_id, note="note_too_long")
    if written is None:
        raise HTTPException(status_code=404, detail="No such contact.")
    if "next_step" in written:
        request.app.state.contacts.patch(doc_id, next_step=written["next_step"])
    return _back(doc_id, note=note)


@router.post("/contacts/{doc_id}/details")
def save_details(request: Request, doc_id: str, form: Posted):
    """The follow-up note and the notes; an empty one is cleared. The page of
    a person in the tracker posts the notes alone."""
    return _save_details(request, doc_id, {name: form[name] for name in ("next_step", "notes") if name in form}, "details")


@router.post("/contacts/{doc_id}/done")
def finish_step(request: Request, doc_id: str, form: Posted):
    """Clear the follow-up note, and save the notes as they are typed."""
    notes = {"notes": form["notes"]} if "notes" in form else {}
    return _save_details(request, doc_id, {"next_step": "", **notes}, "done")


@router.post("/contacts/{doc_id}/identity")
def save_identity(request: Request, doc_id: str, form: Posted):
    """The company and the two addresses. A bad address saves nothing."""
    db = clients.firestore_client()
    _, stored = _existing(db, doc_id)
    first, second = (form.get(field, stored.get(field) or "") for field in reads.EMAIL_FIELDS)
    try:
        emails.set_addresses(db, doc_id, first, second, now=clock.utcnow())
    except ValueError:
        return _back(doc_id, note="bad_address")
    _patch_talk(request, db, doc_id)
    if "company" in form:
        request.app.state.contacts.patch(doc_id, **(reads.update_details(db, doc_id, {"company": form["company"]}) or {}))
    return _back(doc_id, note="identity")


def _patch_talk(request: Request, db, doc_id: str) -> None:
    """Let the list and Need my answer follow this contact's conversation now."""
    request.app.state.contacts.patch(doc_id, **projection.talk(pipeline.load_transcripts(db, [doc_id]).get(doc_id)))


@router.post("/contacts/{doc_id}/log")
def log_entry(request: Request, doc_id: str, form: Posted):
    """Add a call or a meeting to the conversation."""
    try:
        day = date.fromisoformat(form.get("date", ""))
    except ValueError:
        return _back(doc_id, note="log_date")
    db = clients.firestore_client()
    try:
        entry_id = reads.log_communication(
            db, doc_id, form.get("channel", ""), day, form.get("note", ""),
            created_by="webapp", tz=request.app.state.outreach.tz, now=clock.utcnow(),
        )
    except ValueError as error:
        return _back(doc_id, note=f"log_{error}")
    if entry_id is None:
        raise HTTPException(status_code=404, detail="No such contact.")
    _patch_talk(request, db, doc_id)
    return _back(doc_id, note="logged")


@router.post("/contacts/{doc_id}/log/{entry_id}/remove")
def remove_entry(request: Request, doc_id: str, entry_id: str):
    """Delete a call or a meeting. An email cannot be removed here."""
    db = clients.firestore_client()
    removed = reads.remove_logged(db, doc_id, entry_id)
    if removed:
        _patch_talk(request, db, doc_id)
    return _back(doc_id, note="removed" if removed else "not_removed")
