"""`webapp.suggested`: the Suggested screen. Firestore is `FakeFirestore`,
LinkedIn is `FakeUnipile`, the outreach service a recorder in place of
`routine.call_tool`, and Gemini a fake in place of `compose.gemini`."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lib.unipile import errors as unipile_errors
from linkedinmcp import clients, clock, queue
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_unipile import FakeUnipile, chat, provider_id_of, seed_contact, seed_item, seed_message
from tests.webapp.conftest import outreach_settings, webapp_settings
from webapp import app as webapp_app, compose, projection, routine, suggested

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)  # 07:00 in Chicago
POSTED = datetime(2026, 9, 8, 15, 0, tzinfo=UTC)
TOKEN = "form-token-0123456789"
DRAFT = "Hi Ann, your post on denial appeals named the payer I hear about most."
REPLY = "Hi Ann, happy to share the overview."


@pytest.fixture
def db(monkeypatch):
    db = FakeFirestore()
    seed_contact(db, "ann", firstName="Ann", lastName="Lee", industry="Pathology", pipeline_stage="prospect", summary="Ann runs a lab.")
    seed_message(db, "m1", "ann", is_sender=1, timestamp=datetime(2026, 9, 1, 12, 0, tzinfo=UTC), text="Thanks for connecting")
    db.collection("activity").document("ann").set({
        "doc_id": "ann", "name": "Ann Lee", "profile_url": "https://www.linkedin.com/in/ann",
        "updated_at": NOW - timedelta(hours=2), "last_activity": POSTED,
        "suggested_message": DRAFT, "suggested_message_updated_at": NOW - timedelta(hours=1),
        "posts": [{"date": POSTED, "text": "Denial appeals at our lab", "share_url": "https://www.linkedin.com/posts/ann-1",
                   "author": "Ann Lee", "is_repost": False}],
        "comments": [{"date": POSTED - timedelta(days=1), "text": "Agreed on prior auth", "post_id": "7",
                      "post": {"author": "Bob Ray", "text": "Prior auth is broken", "url": "https://www.linkedin.com/posts/bob-7"}}],
        "reactions": [{"date": None, "value": "PRAISE", "post_id": "8", "post": None}],
        "profile_changes": [], "errors": [],
    })
    db.collection("activity").document("old").set({
        "doc_id": "old", "name": "Old Draft", "last_activity": NOW - timedelta(days=2000), "suggested_message": "Old one",
    })
    monkeypatch.setattr(clients, "firestore_client", lambda: db)
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    return db


@pytest.fixture
def linkedin(monkeypatch):
    fake = FakeUnipile(chats=[chat("chat-1", provider_id_of("ann"))])
    monkeypatch.setattr(clients, "unipile_client", lambda: fake)
    return fake


@pytest.fixture
def outreach(monkeypatch):
    calls = []

    async def call_tool(url, api_key, name, arguments):
        calls.append((name, arguments))
        return {"ok": True, "job_id": f"{name}:1", "status": "queued"}

    monkeypatch.setattr(routine, "call_tool", call_tool)
    return calls


@pytest.fixture
def client(db, linkedin, outreach):
    contacts = projection.Contacts(lambda: db)
    contacts.rebuild()
    with TestClient(webapp_app.create_app(webapp_settings(), outreach=outreach_settings(), contacts=contacts)) as client:
        yield client


def _stored(db) -> dict:
    return db.collection("activity").document("ann").get().to_dict()


def _manual(db, doc_id: str) -> list[dict]:
    return [item for item in queue.items_for_contact(db, doc_id) if item.get("kind") == queue.MANUAL]


def test_the_list_shows_drafts_and_queued_messages_with_a_view_switch(client, db):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY)  # pending
    both = client.get("/suggested").text
    assert REPLY[:30] in both and DRAFT[:40] in both and "Old Draft" in both
    assert both.index(REPLY[:30]) < both.index(DRAFT[:40])  # queue rows first
    assert "2 drafts, 1 queued" in both and ">pending<" in both and ">reply<" in both
    queued = client.get("/suggested?show=queue").text
    assert REPLY[:30] in queued and "Old Draft" not in queued
    drafts = client.get("/suggested?show=drafts").text
    assert REPLY[:30] not in drafts and "Old Draft" in drafts
    assert REPLY[:30] in client.get("/suggested?show=bogus").text


def test_send_approved_on_the_list_counts_and_starts_the_bulk_send(client, db, outreach):
    assert "Send approved (0)</button>" in client.get("/suggested").text
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="follow_up")  # approved
    assert "Send approved (1)</button>" in client.get("/suggested").text
    client.post("/routine/send-approved", follow_redirects=False)
    assert outreach == [("send_messages", {"include_manual": True, "dry_run": False})]


def test_the_list_shows_every_draft_with_no_day_filter(client):
    page = client.get("/suggested").text
    assert 'href="/suggested/ann" target="_blank"' in page and "prospect" in page and DRAFT[:40] in page
    assert "2 drafts," in page and "Old Draft" in page  # activity 2,000 days old
    assert 'name="days"' not in page


def test_the_page_shows_the_same_conversation_without_a_log_form(client, db):
    db.collection("communications").document("mail.1").set({
        "channel": "email", "contact_doc_ids": ["ann"], "from_doc_ids": ["ann"], "from_name": "Ann Lee", "is_sender": 0,
        "timestamp": POSTED, "subject": "Pricing", "text": "Here is more.",
    })
    db.collection("communications").document("log.1").set({
        "channel": "call", "contact_doc_ids": ["ann"], "is_sender": None, "timestamp": POSTED, "text": "Wants a demo",
    })
    page = client.get("/suggested/ann").text
    assert "Here is more." in page and "Wants a demo" in page and 'data-filter="email"' in page
    assert 'Our conversation <span class="count">3</span>' in page and "/log" not in page


def test_the_page_shows_the_draft_and_what_they_did_newest_first(client):
    page = client.get("/suggested/ann").text
    assert f'data-saved="{DRAFT}"' in page and "https://www.linkedin.com/posts/ann-1" in page
    assert page.index("Denial appeals at our lab") < page.index("Agreed on prior auth") < page.index("Reacted praise")
    assert "Prior auth is broken" in page and "Bob Ray" in page and "could not be read" in page
    assert page.index('id="panel-activity"') < page.index('id="panel-conversation" aria-labelledby="tab-conversation" hidden')
    assert page.index('id="panel-conversation"') < page.index("Thanks for connecting")  # the thread, in its tab
    assert client.get("/suggested/nobody").status_code == 404


def test_save_stores_the_draft_and_clear_deletes_it(client, db):
    response = client.post("/suggested/ann/save", data={"text": "  Hi Ann, shorter.  "}, follow_redirects=False)
    assert response.headers["location"] == "/suggested/ann?saved=07%3A00"
    assert (_stored(db)["suggested_message"], _stored(db)["suggested_message_updated_at"]) == ("Hi Ann, shorter.", NOW)
    assert "Saved at 07:00." in client.get(response.headers["location"]).text

    refused = client.post("/suggested/ann/save", data={"text": "x" * 1201})
    assert refused.status_code == 200 and "Not saved: 1201 characters, the limit is 1200." in refused.text
    assert "press Clear to delete the draft" in client.post("/suggested/ann/save", data={"text": "  "}).text
    assert _stored(db)["suggested_message"] == "Hi Ann, shorter."

    response = client.post("/suggested/ann/clear", follow_redirects=False)
    assert response.headers["location"] == "/suggested/ann?cleared=07%3A00"
    assert _stored(db)["suggested_message"] is None and "suggested_message_sent_at" not in _stored(db)
    page = client.get(response.headers["location"]).text
    assert "Draft cleared at 07:00." in page and "write a new message here" in page and 'name="text"' in page

    client.post("/suggested/ann/save", data={"text": "Hi Ann, a new one."})  # from scratch, after Clear
    assert _stored(db)["suggested_message"] == "Hi Ann, a new one."


def test_rework_rewrites_the_draft_with_the_activity_as_context(client, monkeypatch):
    calls = []

    async def generate_content(*, model, contents, config):
        calls.append((contents, config))
        return SimpleNamespace(text=" Hi Ann, about your appeals post. ", model_version="gemini-3.1-pro-preview-01-2026",
                               candidates=[], usage_metadata=None)

    monkeypatch.setattr(compose, "gemini", lambda: SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))))
    answer = client.post("/suggested/ann/rework", json={"text": DRAFT, "instructions": "shorter"}).json()
    assert answer["ok"] and answer["text"] == "Hi Ann, about your appeals post."
    [(contents, config)] = calls
    assert "Ann runs a lab." in contents and "Me: Thanks for connecting" in contents
    assert "2026-09-08 Posted: Denial appeals at our lab" in contents
    assert "Commented: Agreed on prior auth -- on a post by Bob Ray: Prior auth is broken" in contents
    assert contents.endswith(f"DRAFT\n{DRAFT}\n\nINSTRUCTIONS\nshorter")
    assert config.system_instruction.startswith("You revise LinkedIn messages for Vitali. Recovr by Pinnacle Services")
    assert config.system_instruction.endswith(compose.STYLE) and "At most 1200 characters" in config.system_instruction
    assert client.post("/suggested/ann/rework", json={"text": " "}).json()["ok"] is False


def test_send_tags_the_message_and_records_the_send_on_the_activity_record(client, db, linkedin, outreach):
    response = client.post("/suggested/ann/send", data={"text": DRAFT, "token": TOKEN}, follow_redirects=False)
    assert response.headers["location"] == "/suggested/ann?sent=07%3A00&sync=started"
    assert linkedin.messaging.attempts == [("send_message", "chat-1", DRAFT)]
    [item] = [item for item in queue.items_for_contact(db, "ann") if item.get("kind") == queue.MANUAL]
    assert (item["status"], item["tags"]) == ("sent", ["manual", "activity"])
    stored = _stored(db)
    assert (stored["suggested_message"], stored["suggested_message_updated_at"], stored["suggested_message_sent_at"]) == (None, NOW, NOW)
    assert outreach == [("sync_messages", {"classify": True, "dry_run": False})]
    page = client.get(response.headers["location"]).text  # the same page, the message locked
    assert "Sent at 07:00. Sync Messages started" in page and f"readonly>{DRAFT}</textarea>" in page
    assert "formaction" not in page and "Rework with AI</button>" not in page
    assert 'href="/suggested/ann"' not in client.get("/suggested").text


def test_a_refused_send_keeps_the_text_and_records_nothing(client, db, linkedin, outreach):
    seed_contact(db, "ann", firstName="Ann", handling="exclude")
    response = client.post("/suggested/ann/send", data={"text": "Edited text", "token": TOKEN})
    assert response.status_code == 200 and "Their handling is exclude" in response.text and "Edited text" in response.text
    assert _stored(db)["suggested_message"] == DRAFT and "suggested_message_sent_at" not in _stored(db)
    assert linkedin.messaging.attempts == [] and outreach == []


def test_approve_stores_an_approved_item_and_locks_the_page(client, db, linkedin, outreach):
    response = client.post("/suggested/ann/approve", data={"text": DRAFT, "token": TOKEN}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/suggested/ann?approved=07%3A00"
    [item] = [item for item in queue.items_for_contact(db, "ann") if item.get("kind") == queue.MANUAL]
    assert (item["status"], item["approved_by"], item["text"], item["tags"]) == ("approved", "human", DRAFT, ["manual", "activity"])
    assert linkedin.messaging.attempts == [] and outreach == []
    stored = _stored(db)
    assert (stored["suggested_message"], stored["suggested_message_updated_at"], stored["suggested_message_approved_at"]) == (None, NOW, NOW)
    assert "suggested_message_sent_at" not in stored
    page = client.get(response.headers["location"]).text  # the same page, the approved message in the queue section
    assert "Approved at 07:00. It waits in the queue: nothing was sent." in page
    assert "manual, approved, queued by webapp" in page and f">{DRAFT}</textarea>" in page
    assert "it is the queued message above" in page and "Rework with AI</button>" not in page
    listed = client.get("/suggested").text  # no longer a draft: a queue row
    assert "<td>manual</td><td>approved</td>" in listed and listed.count('href="/suggested/ann"') == 1


def test_the_suggested_page_shows_approve_before_send(client):
    page = client.get("/suggested/ann").text
    assert 'class="success" formaction="/suggested/ann/approve">Approve</button>' in page
    assert page.index(">Approve</button>") < page.index(">Send</button>")


def test_a_refused_approve_on_the_suggested_page_offers_to_cancel_and_approve(client, db):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply")
    response = client.post("/suggested/ann/approve", data={"text": DRAFT, "token": TOKEN})
    assert response.status_code == 200
    assert 'formaction="/suggested/ann/approve">Cancel it and approve mine</button>' in response.text


def test_a_queued_reply_shows_above_the_draft_with_send_approve_and_reject(client, db):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY)
    page = client.get("/suggested/ann").text
    assert "Queued message" in page and "reply, pending, queued by agent" in page and f">{REPLY}</textarea>" in page
    for action in ("queued/send", "queued/approve", "queued/reject"):
        assert f"/suggested/ann/{action}" in page
    assert page.index("Queued message") < page.index("data-saved=")


def test_queued_send_cancels_the_item_and_sends_the_edited_text(client, db, linkedin, outreach):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY, tags=["stage-1"])
    response = client.post("/suggested/ann/queued/send", follow_redirects=False,
                           data={"text": "Hi Ann, edited.", "token": TOKEN, "queue_id": "agent:ann:20260910"})
    assert response.headers["location"] == "/suggested/ann?sent=07%3A00&sync=started"
    assert queue.get(db, "agent:ann:20260910")["status"] == "cancelled"
    assert linkedin.messaging.attempts == [("send_message", "chat-1", "Hi Ann, edited.")]
    [item] = _manual(db, "ann")
    assert (item["status"], item["tags"]) == ("sent", ["manual", "stage-1"])
    assert _stored(db)["suggested_message"] == DRAFT and "suggested_message_sent_at" not in _stored(db)


def test_queued_approve_replaces_the_item_with_an_approved_manual_one(client, db, linkedin):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY)
    response = client.post("/suggested/ann/queued/approve", follow_redirects=False,
                           data={"text": REPLY, "token": TOKEN, "queue_id": "agent:ann:20260910"})
    assert response.headers["location"] == "/suggested/ann?approved=07%3A00"
    assert queue.get(db, "agent:ann:20260910")["status"] == "cancelled"
    [item] = _manual(db, "ann")
    assert (item["status"], item["approved_by"], item["text"]) == ("approved", "human", REPLY)
    assert linkedin.messaging.attempts == []


def test_reject_cancels_the_queued_item(client, db, linkedin):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY)
    response = client.post("/suggested/ann/queued/reject", data={"queue_id": "agent:ann:20260910"}, follow_redirects=False)
    assert response.headers["location"] == "/suggested/ann?rejected=07%3A00"
    item = queue.get(db, "agent:ann:20260910")
    assert (item["status"], item["cancel_reason"]) == ("cancelled", "rejected in the contacts webapp")
    assert _stored(db)["suggested_message"] == DRAFT and linkedin.messaging.attempts == []
    assert "Rejected at 07:00. Nothing was sent." in client.get(response.headers["location"]).text


def test_rejecting_an_item_approved_here_restores_the_draft(client, db):
    client.post("/suggested/ann/approve", data={"text": DRAFT, "token": TOKEN})
    [item] = _manual(db, "ann")
    page = client.get("/suggested/ann").text
    assert "Queued message" in page and "Approved message</h2>" not in page  # shown once
    client.post("/suggested/ann/queued/reject", data={"queue_id": item["id"]})
    assert queue.get(db, item["id"])["status"] == "cancelled" and _stored(db)["suggested_message"] == DRAFT
    assert f'data-saved="{DRAFT}"' in client.get("/suggested/ann").text  # editable again


def test_a_contact_without_an_activity_record_opens_when_a_message_is_queued(client, db):
    seed_contact(db, "bob", firstName="Bob", lastName="Ray")
    assert client.get("/suggested/bob").status_code == 404
    seed_item(db, "agent:bob:20260910", "bob", now=NOW, kind="reply", text=REPLY)
    page = client.get("/suggested/bob").text
    assert "Queued message" in page and "No activity record" in page and "/suggested/bob/save" not in page


def test_a_queued_item_no_longer_open_is_refused(client, db, linkedin):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="follow_up", text=REPLY)
    queue.cancel(db, "agent:ann:20260910", "test", NOW)
    for action in ("send", "approve", "reject"):
        response = client.post(f"/suggested/ann/queued/{action}",
                               data={"text": REPLY, "token": TOKEN, "queue_id": "agent:ann:20260910"})
        assert response.status_code == 200 and "no longer queued" in response.text
    seed_item(db, "agent:bob:20260910", "bob", now=NOW, kind="follow_up")
    response = client.post("/suggested/ann/queued/reject", data={"queue_id": "agent:bob:20260910"})
    assert "no longer queued" in response.text and queue.get(db, "agent:bob:20260910")["status"] == "approved"
    assert linkedin.messaging.attempts == [] and _manual(db, "ann") == []


def test_a_queued_item_cancelled_after_the_first_check_is_not_sent(client, db, linkedin, monkeypatch):
    item = seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="follow_up", text=REPLY)
    queue.cancel(db, "agent:ann:20260910", "the sync found a reply", NOW)
    monkeypatch.setattr(suggested, "_open_queued", lambda doc_id, queue_id: item)  # cancelled between the two reads
    for action in ("send", "approve"):
        response = client.post(f"/suggested/ann/queued/{action}",
                               data={"text": REPLY, "token": TOKEN, "queue_id": "agent:ann:20260910", "confirm": "1"})
        assert response.status_code == 200 and "no longer queued" in response.text
    assert linkedin.messaging.attempts == [] and _manual(db, "ann") == []


def test_a_queued_send_linkedin_refuses_shows_the_refusal_and_keeps_the_text(client, db, linkedin):
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text=REPLY)
    linkedin.messaging.send_error = unipile_errors.NotFound(status=404, title="no such chat")
    response = client.post("/suggested/ann/queued/send",
                           data={"text": "Hi Ann, edited.", "token": TOKEN, "queue_id": "agent:ann:20260910"})
    assert response.status_code == 200 and "Not sent: LinkedIn answered NotFound." in response.text
    assert ">Hi Ann, edited.</textarea>" in response.text


def test_a_contact_without_an_activity_record_keeps_its_page_after_a_reject(client, db):
    seed_contact(db, "bob", firstName="Bob", lastName="Ray")
    seed_item(db, "agent:bob:20260910", "bob", now=NOW, kind="reply", text=REPLY)
    page = client.post("/suggested/bob/queued/reject", data={"queue_id": "agent:bob:20260910"}).text
    assert "Rejected at 07:00. Nothing was sent." in page and "Queued message" not in page
    stale = client.post("/suggested/bob/queued/reject", data={"queue_id": "agent:bob:20260910"})
    assert stale.status_code == 200 and "no longer queued" in stale.text


def test_queued_buttons_keep_a_draft_newer_than_the_approval(client, db, linkedin, outreach):
    client.post("/suggested/ann/approve", data={"text": DRAFT, "token": TOKEN})
    client.post("/suggested/ann/save", data={"text": "Draft B"})  # newer activity, a newer draft
    [first] = _manual(db, "ann")
    client.post("/suggested/ann/queued/approve", data={"text": DRAFT, "token": "form-token-approve-1", "queue_id": first["id"]})
    assert _stored(db)["suggested_message"] == "Draft B"
    [second] = [item for item in _manual(db, "ann") if item["status"] == "approved"]
    client.post("/suggested/ann/queued/send",
                data={"text": DRAFT, "token": "form-token-send-00001", "queue_id": second["id"], "confirm": "1"})
    assert linkedin.messaging.attempts == [("send_message", "chat-1", DRAFT)] and _stored(db)["suggested_message"] == "Draft B"
    client.post("/suggested/ann/approve", data={"text": "Draft B", "token": "form-token-approve-2"})
    client.post("/suggested/ann/save", data={"text": "Draft C"})
    [third] = [item for item in _manual(db, "ann") if item["status"] == "approved"]
    client.post("/suggested/ann/queued/reject", data={"queue_id": third["id"]})
    assert _stored(db)["suggested_message"] == "Draft C"
