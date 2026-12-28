"""`linkedinmcp.tracker`: matching the rows Claude read in the tracker Sheet
to people, and storing the copy. Nothing here opens or changes a Sheet."""

from datetime import UTC, datetime, timedelta

import pytest

from linkedinmcp import contacts, emails, tracker
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_unipile import seed_contact, store_snapshot

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
SHEET = "https://claude.ai/sheet/1"


@pytest.fixture
def db():
    db = FakeFirestore()
    seed_contact(db, "ann-lee", firstName="Ann", lastName="Lee", pipeline_stage="lead", email1="Ann@X.com")
    seed_contact(db, "bob", firstName="Bob", pipeline_stage="prospect", handling="manual", last_reply_date=NOW)
    return db


def read(db, *entries, sheet_url=SHEET, complete=False, dry_run=False, now=NOW):
    listed = [tracker.Entry(**{"name": "Somebody", **entry}) for entry in entries]
    return tracker.read(db, listed, sheet_url=sheet_url, complete=complete, dry_run=dry_run, now=now)


def analysis(db, doc_id):
    return db.collection("analysis").document(doc_id).get().to_dict()


@pytest.mark.parametrize(("entry", "by"), [
    ({"doc_id": "ann-lee", "profile_url": "https://www.linkedin.com/in/bob"}, "doc_id"),
    ({"profile_url": "https://www.linkedin.com/in/ann-lee"}, "profile"),
    ({"profile_url": "linkedin.com/in/Ann-Lee/?utm=1"}, "profile"),
    ({"profile_url": "https://www.linkedin.com/in/ann%2Dlee/"}, "profile"),
    ({"profile_url": "https://www.linkedin.com/in/ann-lee", "emails": ["new@x.com"]}, "profile"),
    ({"emails": [" ann@x.com "]}, "address"),
    ({"profile_url": "https://www.linkedin.com/in/nobody", "emails": ["ann@x.com"]}, "address"),
])
def test_a_person_is_found_by_id_then_link_then_address(db, entry, by):
    [row] = read(db, entry)["matched"]
    assert (row["entry"], row["doc_id"], row["contact"], row["by"]) == (1, "ann-lee", "Ann Lee", by)


def test_an_id_stored_percent_encoded_is_found(db):
    seed_contact(db, "jos%c3%a9", firstName="José")
    [row] = read(db, {"profile_url": "https://www.linkedin.com/in/jos%C3%A9/"})["matched"]
    assert row["doc_id"] == "jos%c3%a9"


def test_a_row_that_matches_nobody_is_listed_not_created(db):
    before = store_snapshot(db)
    result = read(db, {"doc_id": "bob"}, {"name": "Sam Roe", "company": "Acme", "emails": ["sam@acme.com"]})
    assert result["unmatched"] == [{"entry": 2, "name": "Sam Roe", "company": "Acme", "has_address": True}]
    assert set(store_snapshot(db)["analysis"]) == set(before["analysis"])


@pytest.mark.parametrize(("entries", "reasons"), [
    ([{"doc_id": "bob"}, {"profile_url": "https://www.linkedin.com/in/bob"}], ["same_person_twice", "same_person_twice"]),
    ([{"profile_url": "https://www.linkedin.com/in/bob", "emails": ["ann@x.com"]}], ["two_people"]),
    ([{"doc_id": "bob", "follow_up_on": "Sep 14"}], ["bad_date"]),
    ([{"doc_id": "bob", "emails": ["bob at x"]}], ["bad_address"]),
    ([{"doc_id": "ghost"}], ["no_such_contact"]),
    ([{"doc_id": "a/b"}], ["no_such_contact"]),
])
def test_unclear_entries_are_listed_and_not_stored(db, entries, reasons):
    before = store_snapshot(db)
    result = read(db, *entries)
    assert [(row["entry"], row["name"], row["reason"]) for row in result["conflicts"]] == [
        (number, "Somebody", reason) for number, reason in enumerate(reasons, 1)
    ]
    assert result["matched"] == [] and store_snapshot(db) == before


def test_the_preview_writes_nothing_and_shows_what_to_check(db):
    before = store_snapshot(db)
    result = read(
        db, {"name": "Bob R", "doc_id": "bob", "status": "Replied", "follow_up_on": "2026-09-09", "next_step": "Call"},
        {"doc_id": "ann-lee", "follow_up_on": "2026-09-14"}, dry_run=True,
    )
    assert result["matched"] == [
        {"entry": 1, "name": "Bob R", "doc_id": "bob", "contact": "Bob", "by": "doc_id", "stage": "prospect",
         "handling": "manual", "status": "Replied", "follow_up_on": "2026-09-09", "message_after_follow_up": True,
         "old_address_kept": False},
        {"entry": 2, "name": "Somebody", "doc_id": "ann-lee", "contact": "Ann Lee", "by": "doc_id", "stage": "lead",
         "handling": None, "status": None, "follow_up_on": "2026-09-14", "message_after_follow_up": False,
         "old_address_kept": False},
    ]
    assert (result["dry_run"], result["stored"]) == (True, 0) and store_snapshot(db) == before


def test_the_copy_is_stored_and_stage_and_handling_are_never_changed(db):
    result = read(db, {
        "doc_id": "bob", "company": "Acme", "status": "Replied", "next_step": "Call", "follow_up_on": "2026-09-14",
        "emails": ["Bob@Acme.com", "bob@home.com", "bob@old.com"],
    })
    assert result["stored"] == 1
    assert analysis(db, "bob") == {
        "firstName": "Bob", "pipeline_stage": "prospect", "handling": "manual", "last_reply_date": NOW,
        "company": "Acme", "email1": "bob@acme.com", "email2": "bob@home.com", "tracker_read_at": NOW, "addresses_added_at": NOW,
        "tracker": {
            "sheet_url": SHEET, "company": "Acme", "status": "Replied", "next_step": "Call", "follow_up_on": "2026-09-14",
            "emails": ["bob@acme.com", "bob@home.com", "bob@old.com"],
        },
    }


def test_a_filled_address_is_not_replaced(db):
    read(db, {"doc_id": "ann-lee", "emails": ["ann@x.com", "ann@new.com"], "company": "New"})
    stored = analysis(db, "ann-lee")
    assert (stored["email1"], stored["email2"]) == ("Ann@X.com", "ann@new.com")
    assert contacts.addresses(stored) == {"ann@x.com", "ann@new.com"}
    read(db, {"doc_id": "ann-lee", "company": "Other", "emails": ["third@x.com"]})
    assert analysis(db, "ann-lee")["company"] == "New"
    assert "third@x.com" in contacts.addresses(analysis(db, "ann-lee"))


def test_a_complete_read_releases_people_who_left(db):
    seed_contact(db, "cat", firstName="Cat")
    seed_contact(db, "dan", firstName="Dan")
    read(db, {"doc_id": "bob"}, {"doc_id": "ann-lee"}, {"doc_id": "cat"})
    read(db, {"doc_id": "dan"}, sheet_url="https://claude.ai/sheet/2")

    assert read(db, {"doc_id": "bob"})["released"] == []  # not a complete read
    later = NOW + timedelta(days=1)
    preview = read(db, {"doc_id": "bob"}, {"doc_id": "cat", "follow_up_on": "soon"}, complete=True, dry_run=True, now=later)
    assert preview["released"] == [{"doc_id": "ann-lee", "name": "Ann Lee"}] and analysis(db, "ann-lee")["tracker"]
    read(db, {"doc_id": "bob"}, {"doc_id": "cat", "follow_up_on": "soon"}, complete=True, sheet_url=f"{SHEET}?tab=2", now=later)

    assert (analysis(db, "ann-lee")["tracker"], analysis(db, "ann-lee")["tracker_read_at"]) == (None, None)
    assert [analysis(db, doc_id)["tracker_read_at"] for doc_id in ("bob", "cat", "dan")] == [later, NOW, NOW]
    with pytest.raises(ValueError, match="^entries$"):
        read(db, complete=True)


def test_an_address_the_tracker_adds_takes_its_stored_mail(db):
    store = {"mailbox": "me@mine.com", "finished": [], "through": NOW, "now": NOW}
    emails.store(db, [emails.Message(
        id="g1", thread_id="t", date=NOW, sender="ann@x.com", to=["bob@acme.com"], text="Hi",
    )], **store)
    read(db, {"doc_id": "bob", "emails": ["bob@acme.com"]})
    [copy] = db.collection("communications").stream()
    assert copy.to_dict()["contact_doc_ids"] == ["ann-lee", "bob"]


def test_an_address_the_sheet_no_longer_has_is_reported(db):
    """It stays on the contact: it can be their old address or another person's."""
    read(db, {"doc_id": "bob", "emails": ["wrong@x.com"]})
    assert read(db, {"doc_id": "bob", "emails": ["wrong@x.com"]}, dry_run=True)["matched"][0]["old_address_kept"] is False
    assert read(db, {"doc_id": "bob"}, dry_run=True)["matched"][0]["old_address_kept"] is False  # none sent
    for dry_run in (True, False):
        assert read(db, {"doc_id": "bob", "emails": ["right@x.com"]}, dry_run=dry_run)["matched"][0]["old_address_kept"] is True
    assert contacts.addresses(analysis(db, "bob")) == {"wrong@x.com", "right@x.com"}


def test_the_preview_counts_the_emails_a_read_would_delete(db):
    seed_contact(db, "cat", firstName="Cat", email1="c1@x.com", email2="c2@x.com")
    read(db, {"doc_id": "cat", "emails": ["c3@x.com"]})
    copies = [emails.Message(id=f"g{n}", thread_id="t", date=NOW, sender=sender, to=["me@mine.com"], text="Hi")
              for n, sender in enumerate(("c3@x.com", "c3@x.com", "c1@x.com"))]
    emails.store(db, copies, mailbox="me@mine.com", finished=["cat"], through=NOW, now=NOW)
    before = store_snapshot(db)

    assert read(db, {"doc_id": "cat", "emails": ["c3@x.com"]}, dry_run=True)["emails_deleted"] == 0
    assert read(db, {"doc_id": "cat"}, dry_run=True)["emails_deleted"] == 2
    assert read(db, {"doc_id": "bob"}, complete=True, dry_run=True)["emails_deleted"] == 2
    assert store_snapshot(db) == before
    assert read(db, {"doc_id": "cat"})["emails_deleted"] == 2
    assert len(list(db.collection("communications").stream())) == 1

    read(db, {"doc_id": "cat", "emails": ["c3@x.com"]}, now=NOW + timedelta(days=1))
    assert emails.copied_through(analysis(db, "cat")) is None  # the two are read again


def test_a_wrong_id_releases_nobody_the_row_points_to(db):
    read(db, {"doc_id": "bob"}, {"doc_id": "ann-lee"})
    for clue in ({"profile_url": "https://www.linkedin.com/in/ann-lee"}, {"emails": ["ann@x.com"]}):
        result = read(db, {"doc_id": "bob"}, {"doc_id": "ann-le", **clue}, complete=True)
        assert ([row["reason"] for row in result["conflicts"]], result["released"]) == (["no_such_contact"], [])


def test_the_result_holds_no_address(db):
    result = read(
        db, {"emails": ["ann@x.com"]}, {"name": "Sam", "emails": ["sam@acme.com"]}, {"doc_id": "bob", "emails": ["bad@"]},
        complete=True,
    )
    assert "@" not in repr(result)
