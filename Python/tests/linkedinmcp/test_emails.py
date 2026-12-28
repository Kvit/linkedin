"""`linkedinmcp.emails`: whose mail a Claude session may read, and the copies
it stores. Nothing here reaches Gmail: a test hands over the emails."""

from datetime import UTC, datetime, timedelta

import pytest

from linkedinmcp import contacts, emails, queue
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_unipile import seed_contact, seed_item

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
ME = "me@mine.com"


@pytest.fixture
def db():
    return FakeFirestore()


def seed_lead(db, doc_id, **fields):
    seed_contact(db, doc_id, **{"firstName": doc_id.title(), "pipeline_stage": "lead", **fields})


def mail(gmail_id, *, sender, to=(), text=None, at=NOW, **fields):
    return emails.Message(
        id=gmail_id, thread_id="t1", date=at, sender=sender, to=list(to), text=text or gmail_id,
        **{"subject": "Pricing", **fields},
    )


def store(db, messages, *, finished=(), through=NOW):
    return emails.store(db, messages, mailbox=ME, finished=list(finished), through=through, now=NOW)


def copied_through(db, doc_id):
    [row] = [row for row in emails.people(db, mailbox=ME)["people"] if row["doc_id"] == doc_id]
    return row["copied_through"]


def stored(db):
    return {document.id: document.to_dict() for document in db.collection("communications").stream()}


def stored_texts(db, doc_id):
    return sorted(body["text"] for body in stored(db).values() if doc_id in body["contact_doc_ids"])


# --- whose mail may be read ---------------------------------------------------------


def test_only_leads_dated_and_tracker_people_are_listed(db):
    seed_lead(db, "ann", email1="Ann@X.com", email2="ann@home.com")
    seed_contact(db, "bob", firstName="Bob", pipeline_stage="prospect", email1="bob@x.com")
    seed_contact(db, "cat", firstName="Cat", pipeline_stage="prospect", email1="cat@x.com", follow_up_on="2026-10-01")
    seed_contact(db, "dan", firstName="Dan", pipeline_stage="reject", tracker={"emails": ["dan@x.com"]}, tracker_read_at=NOW)
    seed_lead(db, "eve")

    found = emails.people(db, mailbox=ME)

    assert [(row["doc_id"], row["name"], row["addresses"]) for row in found["people"]] == [
        ("ann", "Ann", ["ann@home.com", "ann@x.com"]), ("cat", "Cat", ["cat@x.com"]), ("dan", "Dan", ["dan@x.com"]),
    ]
    assert (found["without_address"], found["own_address"]) == (["Eve"], [])


def test_the_users_own_address_is_never_searched(db):
    seed_lead(db, "ann", email1="ME@mine.com")
    seed_lead(db, "bob", email1="bob@x.com", email2=ME)

    found = emails.people(db, mailbox="Me@Mine.com")

    assert [(row["doc_id"], row["addresses"]) for row in found["people"]] == [("bob", ["bob@x.com"])]
    assert (found["own_address"], found["without_address"]) == (["Ann", "Bob"], [])


# --- storing the copies -------------------------------------------------------------


def test_an_email_is_stored_for_the_people_in_it(db):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_contact(db, "bob", firstName="Bob", pipeline_stage="prospect", email1="bob@x.com")

    result = store(db, [mail(
        "g1", sender="Ann@X.com", sender_name="Ann Lee", to=[ME], cc=["bob@x.com", "zoe@x.com"], text="Hi.\nBye.",
        url="https://mail.google.com/mail/#all/1",
    )])

    assert result == {
        "stored": 1, "already_stored": 0, "refused": [], "wrote": [{"doc_id": "ann", "name": "Ann"}],
        "open_queue": [], "not_marked": [],
    }
    assert stored(db) == {emails.document_id("g1"): {
        "channel": "email", "contact_doc_ids": ["ann", "bob"], "from_doc_ids": ["ann"], "from_name": "Ann Lee",
        "from_address": "ann@x.com", "addresses": ["ann@x.com", "bob@x.com", ME, "zoe@x.com"], "is_sender": 0,
        "timestamp": NOW, "subject": "Pricing", "text": "Hi.\nBye.", "trimmed": False, "chat_id": "t1",
        "url": "https://mail.google.com/mail/#all/1", "mailbox": ME, "copied_at": NOW,
    }}
    assert emails.document_id("g1").startswith("mail.") and len(emails.document_id("g1")) == 37


def test_a_stopped_copy_is_taken_up_again_without_doubles(db):
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [mail("g1", sender="ann@x.com", to=[ME])])
    assert copied_through(db, "ann") is None

    result = store(
        db, [mail("g1", sender="ann@x.com", to=[ME]), mail("g2", sender=ME, to=["ann@x.com"])], finished=["ann"],
    )
    assert copied_through(db, "ann") == NOW
    assert stored_texts(db, "ann") == ["g1", "g2"]
    assert (result["stored"], result["already_stored"], result["wrote"]) == (1, 1, [])


def test_the_copy_is_never_marked_later_than_now(db):
    """A time in the future would leave out the mail that comes until then."""
    seed_lead(db, "ann", email1="ann@x.com")
    result = store(db, [], finished=["ann", "ghost"], through=NOW + timedelta(days=1))
    assert copied_through(db, "ann") == NOW and result["not_marked"] == ["ghost"]
    assert db.collection("analysis").document("ghost").get().exists is False


def test_a_person_who_holds_your_address_too_is_marked_as_copied(db):
    seed_lead(db, "ann", email1="ann@x.com", email2=ME)
    store(db, [], finished=["ann"])
    assert copied_through(db, "ann") == NOW


def test_a_new_address_asks_for_the_whole_history(db):
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [], finished=["ann"])
    emails.set_addresses(db, "ann", "ann@x.com", "ann@home.com", now=NOW)
    assert copied_through(db, "ann") is None


def test_an_address_entered_again_asks_for_the_whole_history(db):
    """Its emails were deleted with it, so what was copied before is not here."""
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [mail("g1", sender="ann@x.com", to=[ME])], finished=["ann"])
    emails.set_addresses(db, "ann", "ann@x.co", "", now=NOW + timedelta(hours=1))
    emails.set_addresses(db, "ann", "ann@x.com", "", now=NOW + timedelta(hours=2))
    assert stored(db) == {} and copied_through(db, "ann") is None

    emails.store(db, [], mailbox=ME, finished=["ann"], through=NOW + timedelta(hours=3), now=NOW + timedelta(hours=3))
    assert copied_through(db, "ann") == NOW + timedelta(hours=3)


def test_an_address_added_while_a_session_reads_is_not_marked_as_copied(db):
    seed_lead(db, "ann", email1="ann@x.com")
    listed_at = NOW
    emails.set_addresses(db, "ann", "ann@x.com", "ann@home.com", now=NOW + timedelta(minutes=5))
    emails.store(db, [], mailbox=ME, finished=["ann"], through=listed_at, now=NOW + timedelta(minutes=9))
    assert copied_through(db, "ann") is None


def test_removing_an_address_keeps_the_time_of_the_copy(db):
    seed_lead(db, "ann", email1="ann@x.com", email2="ann@home.com")
    store(db, [], finished=["ann"])
    emails.set_addresses(db, "ann", "ann@x.com", "", now=NOW + timedelta(hours=1))
    assert copied_through(db, "ann") == NOW


@pytest.mark.parametrize("bad", [float("nan"), 0, ["a@x.com"]])
def test_an_address_that_is_not_text_stops_nobody(db, bad):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_lead(db, "bob", email1=bad)
    found = emails.people(db, mailbox=ME)
    assert ([row["doc_id"] for row in found["people"]], found["without_address"]) == (["ann"], ["Bob"])


def test_an_outlook_forward_is_stored_whole(db):
    seed_lead(db, "ann", email1="ann@x.com")
    text = "See below.\n\nFrom: Bob\nSent: Monday\nTo: Ann\nSubject: Vendor\n\nWe approve the purchase."
    store(db, [mail("g1", sender="ann@x.com", to=[ME], text=text, subject="FW: Vendor")])
    [body] = stored(db).values()
    assert (body["text"], body["trimmed"]) == (text, False)


def test_an_email_with_nobody_in_scope_is_refused(db):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_contact(db, "bob", pipeline_stage="prospect", email1="bob@x.com")

    result = store(db, [mail("g9", sender="bob@x.com", to=[ME]), mail("g10", sender="", to=["ann@x.com"])])

    assert result["refused"] == [{"id": "g9", "reason": "nobody_in_scope"}, {"id": "g10", "reason": "no_sender"}]
    assert stored(db) == {}


def test_the_quoted_part_is_cut_even_when_claude_left_it_in(db):
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [mail("g1", sender="ann@x.com", to=[ME], text="Yes.\n\nOn Mon, Sep 7, 2026 at 9:14 AM Me <me@mine.com> wrote:\n> Can we talk?")])
    [body] = stored(db).values()
    assert (body["text"], body["trimmed"]) == ("Yes.", True)


@pytest.mark.parametrize(("name", "sender", "shown"), [
    ("ann@x.com", "ann@x.com", "Ann"), (None, "ann@x.com", "Ann"), ("", "zoe@x.com", "another person"),
    ("Zoe  Roe", "zoe@x.com", "Zoe Roe"),
])
def test_a_display_name_that_is_an_address_is_replaced(db, name, sender, shown):
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [mail("g1", sender=sender, sender_name=name, to=["ann@x.com", ME])])
    [body] = stored(db).values()
    assert body["from_name"] == shown


def test_people_who_wrote_and_have_an_open_queue_item_are_listed(db):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_item(db, "agent:ann:1", "ann", now=NOW, kind="follow_up")
    before = queue.get(db, "agent:ann:1")

    assert store(db, [mail("g1", sender=ME, to=["ann@x.com"])])["open_queue"] == []
    assert store(db, [mail("g2", sender="ann@x.com", to=[ME])])["open_queue"] == ["ann"]
    assert queue.get(db, "agent:ann:1") == before


def test_your_own_address_on_a_contact_makes_no_email_theirs(db):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_lead(db, "bob", email1=ME)
    store(db, [mail("g1", sender=ME, to=["ann@x.com"])])
    emails.retag(db, {ME})
    [body] = stored(db).values()
    assert (body["contact_doc_ids"], body["from_doc_ids"]) == (["ann"], [])


# --- correcting an address -----------------------------------------------------------


def test_correcting_an_address_removes_the_other_persons_mail(db):
    seed_lead(db, "ann", email1="ann@x.com")
    seed_lead(db, "bob", email1="bob@x.com")
    store(db, [mail("g1", sender="ann@x.com", to=[ME]), mail("g2", sender="ann@x.com", to=[ME, "bob@x.com"])])

    assert emails.set_addresses(db, "ann", "ann@new.com", "", now=NOW) == {"email1": "ann@new.com", "email2": None}

    [body] = stored(db).values()
    assert (body["text"], body["contact_doc_ids"], body["from_doc_ids"]) == ("g2", ["bob"], [])


def test_an_address_added_to_a_second_contact_shows_the_mail_already_stored(db):
    seed_lead(db, "ann", email1="ann@x.com")
    store(db, [mail("g1", sender="ann@x.com", to=[ME, "zoe@x.com"])])
    seed_contact(db, "zoe", firstName="Zoe")

    emails.set_addresses(db, "zoe", " Zoe@X.com ", "", now=NOW)

    assert stored_texts(db, "zoe") == ["g1"] and stored_texts(db, "ann") == ["g1"]


def test_a_bad_address_changes_nothing(db):
    seed_lead(db, "ann", email1="ann@x.com")
    with pytest.raises(ValueError, match="^email2$"):
        emails.set_addresses(db, "ann", "ann@new.com", "not an address", now=NOW)
    assert contacts.addresses(db.collection("analysis").document("ann").get().to_dict()) == {"ann@x.com"}
    assert emails.set_addresses(db, "ghost", "a@x.com", "", now=NOW) is None
