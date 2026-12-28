"""`webapp.contacts`: the Contact screen, read-only, built on
`linkedinmcp.contacts.get_contact` and `conversation`. Firestore is
reached through `clients.firestore_client`, monkeypatched the way
`tests/linkedinmcp/test_app.py`'s `backend` fixture does it."""

import re
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from linkedinmcp import clients, queue
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_unipile import seed_contact, seed_item, seed_message
from tests.webapp.conftest import outreach_settings, webapp_settings
from webapp import app as webapp_app, projection

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(monkeypatch):
    db = FakeFirestore()
    seed_contact(
        db, "ann", firstName="Ann", lastName="Lee", industry="Pathology", pipeline_stage="lead",
        pipeline_reason="asked for pricing", summary="Ann runs a pathology lab.", email1="ann@example.com",
    )
    seed_message(db, "m1", "ann", is_sender=1, timestamp=datetime(2026, 9, 1, 12, 0, tzinfo=UTC), text="Thanks for connecting")
    seed_message(db, "m2", "ann", is_sender=0, timestamp=datetime(2026, 9, 2, 12, 0, tzinfo=UTC), text="What does it cost?")
    seed_item(db, "agent:ann:20260910", "ann", now=NOW, kind="reply", text="Happy to share pricing.")
    db.collection("fetch_queue").document("ann").set({"connected_at": datetime(2026, 8, 20, 15, 0, tzinfo=UTC)})
    db.collection("extracted").document("ann").set({"fullName": "Ann Lee", "miniProfile": {"headline": "Owner, Lee Pathology"}})
    monkeypatch.setattr(clients, "firestore_client", lambda: db)
    return db


@pytest.fixture
def client(db):
    contacts = projection.Contacts(lambda: db)
    contacts.rebuild()
    with TestClient(webapp_app.create_app(webapp_settings(), outreach=outreach_settings(), contacts=contacts)) as client:
        yield client


def test_contact_screen_shows_header_conversation_queue_and_summary(client):
    page = client.get("/contacts/ann")
    assert page.status_code == 200
    assert "Ann Lee" in page.text and "Pathology" in page.text and "asked for pricing" in page.text
    assert "Owner, Lee Pathology" in page.text  # the LinkedIn Helper headline the list shows
    assert "2026-08-20 10:00" in page.text  # connected, in America/Chicago
    assert _entries(page.text) == [("me", "linkedin"), ("them", "linkedin")]
    assert "<p>Thanks for connecting</p>" in page.text and "<p>What does it cost?</p>" in page.text
    assert "1 from Ann, 1 from you" in page.text
    assert "Happy to share pricing." in page.text and "pending" in page.text
    assert "Ann runs a pathology lab." in page.text
    assert "ann@example.com" in page.text  # behind the Google sign-in (the user's decision of 2026-12-28)
    assert "LinkedIn last sent" in page.text and "LinkedIn last reply" in page.text


def _mail(db, mail_id, people=("ann",), *, day=3, is_sender=0, sender=("ann",), text="Hello", **fields):
    """One stored email, as `emails.store` writes it."""
    db.collection("communications").document(mail_id).set({
        "channel": "email", "contact_doc_ids": list(people), "from_doc_ids": list(sender), "from_name": "Ann Lee",
        "from_address": "ann@example.com", "addresses": ["ann@example.com", "me@mine.com"], "mailbox": "me@mine.com",
        "is_sender": is_sender, "timestamp": datetime(2026, 9, day, 12, 0, tzinfo=UTC), "subject": "Pricing", "text": text,
        "url": "https://mail.google.com/mail/#all/1", **fields,
    })


def _entries(page: str) -> list[tuple[str, str]]:
    """The conversation on the page: each entry's side and channel, in order."""
    return re.findall(r'<li class="message (\w+)" data-channel="(\w+)">', page)


def _write(client, path, *, doc_id="ann", **form):
    """Post a form of the contact page and follow it back to the page."""
    response = client.post(f"/contacts/{doc_id}/{path}", data=form, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith(f"/contacts/{doc_id}?")
    return client.get(response.headers["location"]).text


def test_the_page_shows_one_conversation_with_its_channels(client, db):
    assert "data-filter" not in client.get("/contacts/ann").text  # one channel needs no buttons
    _mail(db, "mail.1", text="Dear Vitali,\n\nHere is more.")
    _mail(db, "mail.2", day=4, sender=[], from_name="Zoe Roe")
    db.collection("communications").document("log.1").set({
        "channel": "call", "contact_doc_ids": ["ann"], "is_sender": None, "text": "Wants a demo",
        "timestamp": datetime(2026, 9, 5, 17, 0, tzinfo=UTC),
    })

    page = client.get("/contacts/ann").text

    assert _entries(page) == [("me", "linkedin"), ("them", "linkedin"), ("them", "email"), ("other", "email"), ("note", "call")]
    assert "Dear Vitali,\n\nHere is more." in page and '<p class="subject">Pricing</p>' in page
    assert "Zoe Roe" in page and "Your note" in page and "Sat 05 Sep 2026" in page
    assert re.findall(r'data-filter="(\w+)"', page) == ["all", "linkedin", "email", "call"]


@pytest.mark.parametrize(("url", "linked"), [
    ("https://mail.google.com/mail/?authuser=me#all/1", True), ("https://evil.example/1", False),
    ("javascript:alert(1)", False), (None, False),
])
def test_an_email_links_to_gmail_only(client, db, url, linked):
    _mail(db, "mail.1", url=url)
    page = client.get("/contacts/ann").text
    assert (">Open in Gmail</a>" in page) is linked and "evil.example" not in page and "javascript:" not in page


@pytest.mark.parametrize("trimmed", [True, False])
def test_an_email_that_was_shortened_says_so(client, db, trimmed):
    _mail(db, "mail.1", trimmed=trimmed, url="https://mail.google.com/mail/#all/1")
    assert ("quoted part left out" in client.get("/contacts/ann").text) is trimmed


def test_the_page_says_how_far_email_was_copied(client, db):
    assert "No email copied yet" in client.get("/contacts/ann").text
    copied = {"through": datetime(2026, 12, 28, 15, 0, tzinfo=UTC), "addresses": ["ann@example.com"], "mailbox": "me@mine.com"}
    db.collection("analysis").document("ann").set({"email_copied": copied}, merge=True)
    assert "Email copied through 2026-12-28 09:00" in client.get("/contacts/ann").text
    seed_contact(db, "bob", firstName="Bob")
    assert "copied" not in client.get("/contacts/bob").text


def test_email_text_is_escaped(client, db):
    _mail(db, "mail.1", text="<script>alert(1)</script>", subject="<b>Hi</b>", from_name="<i>Zoe</i>", sender=[])
    page = client.get("/contacts/ann").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert "<b>Hi" not in page and "<i>Zoe" not in page


def test_the_page_shows_and_saves_the_addresses(client, db):
    tracker = {"sheet_url": "https://claude.ai/s/1", "emails": ["ann@example.com", "third@example.com"]}
    db.collection("analysis").document("ann").set({"tracker": tracker, "tracker_read_at": NOW}, merge=True)
    page = client.get("/contacts/ann").text
    assert 'name="email1" value="ann@example.com"' in page and "third@example.com" in page and "from the tracker" in page
    assert 'value="third@example.com"' not in page

    page = _write(client, "identity", company="Lee Pathology", email1="ann@example.com", email2="Ann@Home.com")
    assert "Company and addresses saved." in page and 'value="ann@home.com"' in page and "Lee Pathology" in page
    before = _stored(db)
    page = _write(client, "identity", company="Other", email1="ann at home", email2="")
    assert "Not saved: that is not one email address." in page and _stored(db) == before


def test_the_follow_up_note_is_saved_and_done_clears_it(client, db):
    page = _write(client, "details", next_step="Send pricing", notes="Knows Bob")
    assert "Follow-up and notes saved." in page and 'value="Send pricing"' in page
    assert 'name="follow_up_on"' not in page  # no due date (the user's decision of 2026-12-28)
    page = _write(client, "done")
    stored = _stored(db)
    assert (stored["next_step"], stored["notes"]) == (None, "Knows Bob")
    assert "/done" not in page  # nothing left to finish
    _write(client, "details", next_step="Call", notes="Knows Bob")
    _write(client, "done", next_step="Call", notes="Moved to Ohio")  # typed, then Done
    assert (_stored(db)["next_step"], _stored(db)["notes"]) == (None, "Moved to Ohio")
    _write(client, "details", next_step="", notes="")
    assert _stored(db)["notes"] is None
    page = _write(client, "details", next_step="x" * 121, notes="x")
    assert "Not saved: a follow-up note has up to 120 characters." in page and _stored(db)["notes"] is None


def test_the_list_shows_the_follow_up_note_at_once(client, db):
    _write(client, "details", next_step="Send <pricing>", notes="")
    page = client.get("/contacts").text
    assert "<th>Follow-up</th>" in page and "Send &lt;pricing&gt;" in page
    _write(client, "done")
    assert "Send &lt;pricing&gt;" not in client.get("/contacts").text


def test_a_person_in_the_tracker_shows_the_trackers_step(client, db):
    tracker = {
        "sheet_url": "https://claude.ai/s/1", "status": "Replied", "next_step": "Send the BAA", "follow_up_on": "2026-09-14",
        "emails": [],
    }
    db.collection("analysis").document("ann").set({"tracker": tracker, "tracker_read_at": NOW}, merge=True)
    page = client.get("/contacts/ann").text
    assert "Send the BAA" in page and "2026-09-14" not in page and "Replied" in page and "2026-09-10 07:00" in page
    assert 'href="https://claude.ai/s/1"' in page
    assert 'name="next_step"' not in page and "/done" not in page

    assert "edited in the tracker" in _write(client, "details", next_step="Mine", notes="x")
    assert "notes" not in _stored(db)
    assert "edited in the tracker" in _write(client, "done")
    _write(client, "details", notes="Knows Bob")
    assert _stored(db)["notes"] == "Knows Bob" and _stored(db)["tracker"] == tracker

    db.collection("analysis").document("ann").set({"tracker": {**tracker, "sheet_url": "javascript:alert(1)"}}, merge=True)
    assert "javascript:" not in client.get("/contacts/ann").text


def test_a_call_is_logged_and_removed_from_the_page(client, db):
    _mail(db, "mail.1")
    page = _write(client, "log", channel="meeting", date="2026-09-08", note="Showed the demo")
    assert "Added to the conversation." in page and "Showed the demo" in page and ("note", "meeting") in _entries(page)
    [remove] = re.findall(r'action="/contacts/ann/(log/[^"]+/remove)"', page)  # none for the email
    page = _write(client, remove)
    assert "Removed from the conversation." in page and "Showed the demo" not in page
    assert "Not removed" in _write(client, "log/mail.1/remove") and ("them", "email") in _entries(client.get("/contacts/ann").text)
    for form, shown in (({"date": "2999-01-01"}, "the date is not a date"), ({"note": " "}, "write a note"), ({"channel": "fax"}, "call or a meeting")):
        assert shown in _write(client, "log", **{"channel": "call", "date": "2026-09-08", "note": "x", **form})


def test_the_list_follows_the_call_and_the_company_at_once(client, db):
    def row():
        return projection.contact_row(client.app.state.contacts.frame, "ann")

    assert row()["needs_answer"] is True
    page = _write(client, "log", channel="call", date="2026-09-08", note="Talked")
    assert row()["needs_answer"] is False and row()["activity_at"].day == 8
    _write(client, re.search(r'action="/contacts/ann/(log/[^"]+/remove)"', page)[1])
    assert row()["needs_answer"] is True
    _write(client, "identity", company="Lee Pathology", email1="ann@example.com", email2="")
    assert row()["company"] == "Lee Pathology"


def test_an_email_contact_has_no_message_box(client, db):
    seed_contact(db, "email.deb-00000", firstName="Deb", email1="deb@example.com")
    _mail(db, "mail.1", ["email.deb-00000"], sender=["email.deb-00000"])
    page = client.get("/contacts/email.deb-00000").text
    assert 'name="text"' not in page and "/send" not in page and "Expand with AI" not in page
    assert _entries(page) == [("them", "email")] and "not on LinkedIn" in page


def test_the_forms_of_an_unknown_contact_create_nobody(client, db):
    for path, form in (("details", {"notes": "x"}), ("done", {}), ("identity", {"company": "x"}), ("log", {"channel": "call", "date": "2026-09-08", "note": "x"})):
        assert client.post(f"/contacts/nobody/{path}", data=form, follow_redirects=False).status_code == 404
    assert not db.collection("analysis").document("nobody").get().exists


def test_a_contact_with_no_messages_says_so(client, db):
    seed_contact(db, "bob", firstName="Bob")
    page = client.get("/contacts/bob")
    assert page.status_code == 200
    assert "No messages." in page.text and "Nothing queued." in page.text


def test_an_unknown_contact_is_404(client):
    assert client.get("/contacts/nobody").status_code == 404


def test_the_list_links_each_name_to_its_contact_screen(client):
    assert 'href="/contacts/ann"' in client.get("/contacts").text


def _post(client, doc_id, **form):
    return client.post(f"/contacts/{doc_id}/field", data=form, follow_redirects=False)


def _stored(db, doc_id="ann"):
    return db.collection("analysis").document(doc_id).get().to_dict()


def test_the_dropdowns_start_with_handling_and_show_the_stored_values(client):
    page = client.get("/contacts/ann").text
    order = [page.index(f'name="name" value="{name}"') for name in ("handling", "industry", "function", "seniority", "pipeline_stage")]
    assert order == sorted(order)
    assert '<option value="Pathology" selected>' in page and '<option value="lead" selected>' in page
    assert '<option value="" disabled selected>none</option>' in page  # function is unset


def test_a_classification_edit_writes_the_value_and_marks_it_set_by_hand(client, db):
    response = _post(client, "ann", name="industry", value="RCM")
    assert response.status_code == 303 and response.headers["location"] == "/contacts/ann?saved=industry"
    stored = _stored(db)
    assert (stored["industry"], stored["hand_set"]) == ("RCM", ["industry"]) and stored["hand_set_at"] is not None
    assert stored["email1"] == "ann@example.com"  # merged into the document, never replacing it
    assert projection.contact_row(client.app.state.contacts.frame, "ann")["industry"] == "RCM"  # no Refresh needed
    page = client.get(response.headers["location"]).text
    assert "Industry saved." in page and "set by hand" in page


def test_a_stage_edit_keys_on_the_newest_reply(client, db):
    _post(client, "ann", name="pipeline_stage", value="soft_no")
    stored = _stored(db)
    assert (stored["pipeline_stage"], stored["pipeline_reason"], stored["pipeline_message_id"]) == ("soft_no", "set by hand", "m2")
    assert stored["hand_set"] == ["pipeline_stage"] and stored["pipeline_classified_at"] is not None


def test_handling_exclude_cancels_the_open_queue_item_and_none_clears_it(client, db):
    response = _post(client, "ann", name="handling", value="exclude")
    assert response.headers["location"] == "/contacts/ann?saved=handling&cancelled=1"
    assert _stored(db)["handling"] == "exclude" and "hand_set" not in _stored(db)
    item = db.collection(queue.QUEUE_COLLECTION).document("agent:ann:20260910").get().to_dict()
    assert item["status"] == queue.CANCELLED
    assert "Queued messages cancelled: 1." in client.get(response.headers["location"]).text
    _post(client, "ann", name="handling", value="none")
    assert _stored(db)["handling"] is None


def test_a_value_outside_the_vocabulary_or_an_unknown_contact_writes_nothing(client, db):
    before = _stored(db)
    assert _post(client, "ann", name="industry", value="Bakery").status_code == 400
    assert _post(client, "ann", name="email1", value="x@example.com").status_code == 400
    assert _stored(db) == before
    assert _post(client, "nobody", name="industry", value="RCM").status_code == 404
    assert not db.collection("analysis").document("nobody").get().exists


def test_release_takes_only_that_field_out_of_hand_set(client, db):
    _post(client, "ann", name="industry", value="RCM")
    _post(client, "ann", name="seniority", value="Owner")
    response = client.post("/contacts/ann/release", data={"name": "industry"}, follow_redirects=False)
    assert response.headers["location"] == "/contacts/ann?released=industry"
    assert (_stored(db)["hand_set"], _stored(db)["industry"]) == (["seniority"], "RCM")


def test_the_list_opens_a_contact_in_a_new_tab_and_its_row_can_stay_marked(client):
    page = client.get("/contacts").text

    assert '<a href="/contacts/ann" target="_blank">' in page
    assert '<tr data-row="ann">' in page and 'data-selected-key="contacts:selected"' in page
    assert '<script src="/static/selected-row.js"></script>' in page


def test_an_email_contact_has_no_linkedin_link_on_any_page(client, db):
    seed_contact(db, "email.deb-00000", firstName="Deb", lastName="Lee", pipeline_stage="lead")
    seed_item(db, "agent:email.deb-00000:x", "email.deb-00000", now=NOW, kind="reply", text="old")
    client.app.state.contacts.rebuild()
    for path in ("/contacts/email.deb-00000", "/suggested/email.deb-00000", "/contacts?q=Deb"):
        page = client.get(path)
        assert page.status_code == 200 and "Deb" in page.text
        assert "linkedin.com" not in page.text
    assert "https://www.linkedin.com/in/ann" in client.get("/contacts?q=Ann").text


def test_dismiss_takes_them_off_need_my_answer_until_they_write_again(client, db):
    db.collection("analysis").document("ann").set(
        {"reply_verdict": "needed", "reply_waiting_for": "the price <b>", "reply_message_id": "m2"}, merge=True)
    client.app.state.contacts.rebuild()
    listed = "/contacts?view=needs_answer&sort=last_received_at&dir=desc"
    page = client.get(listed).text
    assert "the price &lt;b&gt;" in page and "Waiting for me (1)" in page and 'name="message_id" value="m2"' in page
    assert "<strong>Waiting for:</strong> the price &lt;b&gt;" in client.get("/contacts/ann").text
    before = _stored(db)

    response = client.post("/contacts/ann/dismiss", data={"message_id": "m2", "to": "list"},
                           headers={"referer": f"http://testserver{listed}"}, follow_redirects=False)

    assert (response.status_code, response.headers["location"]) == (303, listed)
    assert _stored(db) == before | {"reply_dismissed_id": "m2"}  # stage, handling and the rest stay
    page = client.get(listed).text
    assert "Waiting for me (0)" in page and "All who wrote last (1)" in page and 'data-row="ann"' not in page
    assert 'Need my answer <span class="count">0</span>' in page
    assert "dismissed until they write again" in client.get(f"{listed}&reply=all").text

    page = client.get("/contacts/ann").text
    assert "dismissed until they write again" in page and 'action="/contacts/ann/undismiss"' in page
    assert client.post("/contacts/ann/undismiss", follow_redirects=False).headers["location"] == "/contacts/ann?note=undismissed"
    assert "Waiting for me (1)" in client.get(listed).text

    client.post("/contacts/ann/dismiss", data={"message_id": "m2"})
    _mail(db, "mail.9", day=9, text="Any news?")
    client.app.state.contacts.rebuild()
    page = client.get(listed).text
    assert "Waiting for me (1)" in page and "not checked yet" in page


def test_dismiss_never_creates_a_contact_and_needs_a_message(client, db):
    assert client.post("/contacts/nobody/dismiss", data={"message_id": "m2"}).status_code == 404
    assert client.post("/contacts/ann/dismiss", data={"message_id": ""}).status_code == 422
    assert not db.collection("analysis").document("nobody").get().exists
