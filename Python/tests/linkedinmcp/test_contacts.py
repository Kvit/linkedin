"""Tests for `linkedinmcp.contacts`: the read helpers behind the read-only MCP
tools -- `list_contacts`, `get_contact`, `get_conversation` -- run directly
against a seeded `FakeFirestore`, never through the MCP layer.

Every query here is single-field (ruling P2-3): one `where`, chosen by
priority (`stage` > `industry` > `needs_touch` > `since`), or with none of
them two single-field `order_by`s, with every other requested filter applied
in Python. `tags` and `opened_document` instead read their contacts by id. Since
`FakeFirestore` does not log the calls made against it, "which query ran" is
proven by the RESULT SET each filter choice produces (the brief's own
fallback: "assert which query ran if the fake records calls, otherwise the
result set") -- most tests below seed contacts that would appear in the
result under one query shape and not another.

`analysis` and `extracted` both carry fields (`email1`, `email`,
`phoneNumbers`, ...) this module must never return; several tests seed those
fields explicitly and then assert their absence from every returned key.
"""

import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from linkedinmcp import contacts, queue
from tests.linkedinmcp.fake_firestore import FakeFirestore

# Deliberately unlike `OutreachSettings`' defaults (5 and 3), matching the
# CAPS_ENV values `test_mcp_server.py` already uses -- a test that passed
# against the real defaults by accident fails here.
SETTINGS = SimpleNamespace(
    tz="Asia/Kolkata", min_days_between_touches=9, max_touches=2,
    documents_prefix="marketing/", document_link_base="https://info.paypredict.net/d/",
)

NOW = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)


def seed_analysis(db, doc_id, **fields):
    db.collection(contacts.ANALYSIS_COLLECTION).document(doc_id).set(fields)
    return doc_id


def seed_extracted(db, doc_id, **fields):
    db.collection(contacts.EXTRACTED_COLLECTION).document(doc_id).set(fields)


def seed_message(db, msg_id, **fields):
    db.collection("messages").document(msg_id).set(fields)


# --- list_contacts(): server-side filter choice -----------------------------


def test_list_contacts_with_stage_returns_only_that_stage():
    db = FakeFirestore()
    seed_analysis(db, "a", pipeline_stage="lead", last_reply_date=NOW)
    seed_analysis(db, "b", pipeline_stage="prospect", last_reply_date=NOW)

    rows = contacts.list_contacts(db, SETTINGS, NOW, stage="lead")

    assert [row["doc_id"] for row in rows] == ["a"]
    assert rows[0]["stage"] == "lead"


def test_list_contacts_with_industry_returns_only_that_industry():
    db = FakeFirestore()
    seed_analysis(db, "a", industry="Pathology", last_reply_date=NOW)
    seed_analysis(db, "b", industry="RCM", last_reply_date=NOW)

    rows = contacts.list_contacts(db, SETTINGS, NOW, industry="Pathology")

    assert [row["doc_id"] for row in rows] == ["a"]
    assert rows[0]["industry"] == "Pathology"


def test_list_contacts_with_needs_touch_returns_only_prospects_needing_one():
    db = FakeFirestore()
    seed_analysis(
        db, "due", pipeline_stage="prospect", last_sent_date=NOW - timedelta(days=10),
        sent_total=1,
    )
    seed_analysis(db, "not-prospect", pipeline_stage="lead", last_sent_date=NOW - timedelta(days=10))

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["due"]


def test_list_contacts_with_since_returns_only_replies_on_or_after_it():
    db = FakeFirestore()
    seed_analysis(db, "recent", last_reply_date=datetime(2026, 9, 6, tzinfo=UTC))
    seed_analysis(db, "old", last_reply_date=datetime(2026, 9, 1, tzinfo=UTC))

    rows = contacts.list_contacts(db, SETTINGS, NOW, since=date(2026, 9, 5))

    assert [row["doc_id"] for row in rows] == ["recent"]


def test_list_contacts_with_no_filters_orders_by_most_recent_activity():
    db = FakeFirestore()
    seed_analysis(db, "older", last_reply_date=datetime(2026, 9, 1, tzinfo=UTC))
    seed_analysis(db, "newer", last_reply_date=datetime(2026, 9, 8, tzinfo=UTC))

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert [row["doc_id"] for row in rows] == ["newer", "older"]


def test_list_contacts_with_no_filters_includes_someone_messaged_recently_who_never_replied():
    """The default page is the most recently active, a send counting as
    much as a reply: the contact messaged an hour ago leads it, though they
    never replied and older repliers alone would fill the page."""
    db = FakeFirestore()
    for n in range(3):
        seed_analysis(db, f"replied-{n}", last_reply_date=NOW - timedelta(days=10 + n))
    seed_analysis(db, "messaged-today", last_sent_date=NOW - timedelta(hours=1))

    rows = contacts.list_contacts(db, SETTINGS, NOW, limit=2)

    assert [row["doc_id"] for row in rows] == ["messaged-today", "replied-0"]


def test_list_contacts_combines_primary_query_with_python_side_industry_filter():
    """`stage` outranks `industry`, so `industry` is applied in Python on top
    of the server-side `stage` query -- a contact matching `stage` but not
    `industry` must still be excluded.
    """
    db = FakeFirestore()
    seed_analysis(db, "match", pipeline_stage="lead", industry="Pathology", last_reply_date=NOW)
    seed_analysis(db, "wrong-industry", pipeline_stage="lead", industry="RCM", last_reply_date=NOW)

    rows = contacts.list_contacts(db, SETTINGS, NOW, stage="lead", industry="Pathology")

    assert [row["doc_id"] for row in rows] == ["match"]


# --- list_contacts(): needs_touch, one condition per test -------------------


def _qualifying_prospect(db, doc_id="p", **overrides):
    fields = dict(
        pipeline_stage="prospect",
        last_sent_date=NOW - timedelta(days=10),  # >= 9 days (SETTINGS.min_days_between_touches)
        last_reply_date=None,
        sent_total=1,  # < 2 (SETTINGS.max_touches)
        handling=None,
    )
    fields.update(overrides)
    return seed_analysis(db, doc_id, **fields)


def test_needs_touch_baseline_contact_is_included():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_stage_other_than_prospect():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    seed_analysis(
        db, "not-prospect", pipeline_stage="lead", last_sent_date=NOW - timedelta(days=10),
        sent_total=1, handling=None,
    )

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_contact_never_sent_to():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    _qualifying_prospect(db, "never-sent", last_sent_date=None)

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_contact_sent_too_recently():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    _qualifying_prospect(db, "too-recent", last_sent_date=NOW - timedelta(days=3))

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_contact_who_replied_after_the_last_send():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    last_sent = NOW - timedelta(days=10)
    _qualifying_prospect(
        db, "already-replied", last_sent_date=last_sent, last_reply_date=last_sent + timedelta(days=1),
    )

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_contact_at_the_touch_cap():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    _qualifying_prospect(db, "capped", sent_total=SETTINGS.max_touches)  # 2 is not < 2

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_handling_hold_trimmed_and_lowercased():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    _qualifying_prospect(db, "held", handling="  Exclude  ")  # functions.HANDLING_HOLDS

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


def test_needs_touch_excludes_a_contact_with_an_open_queue_item():
    db = FakeFirestore()
    _qualifying_prospect(db, "p")
    _qualifying_prospect(db, "already-queued")
    queue.enqueue(
        db, "agent:already-queued:20260910",
        {"contact_doc_id": "already-queued", "kind": "follow_up", "text": "hi"},
        require_approval=False, now=NOW,
    )

    rows = contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True)

    assert [row["doc_id"] for row in rows] == ["p"]


# --- list_contacts(): name fallback order -----------------------------------


def test_name_uses_analysis_first_and_last_name_when_present():
    db = FakeFirestore()
    seed_analysis(db, "a", firstName="Jane", lastName="Doe", last_reply_date=NOW)
    seed_extracted(db, "a", fullName="Someone Else")

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert rows[0]["name"] == "Jane Doe"


def test_name_falls_back_to_extracted_full_name():
    db = FakeFirestore()
    seed_analysis(db, "a", last_reply_date=NOW)
    seed_extracted(db, "a", fullName="Jane Doe")

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert rows[0]["name"] == "Jane Doe"


def test_name_is_none_when_neither_source_has_one():
    db = FakeFirestore()
    seed_analysis(db, "a", last_reply_date=NOW)

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert rows[0]["name"] is None


def test_headline_comes_from_extracted_occupation():
    db = FakeFirestore()
    seed_analysis(db, "a", last_reply_date=NOW)
    seed_extracted(db, "a", occupation="VP of Revenue Cycle")

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert rows[0]["headline"] == "VP of Revenue Cycle"


def test_headline_falls_back_to_the_linkedin_helper_mini_profile_headline():
    """A profile fetched through Unipile (`lib.unipile.compat.to_lh_document`)
    carries `occupation`; a LinkedIn Helper document keeps its headline only
    at `miniProfile.headline`. `list_contacts` reads a projection of
    `extracted`, so the list is checked as well as `get_contact`."""
    db = FakeFirestore()
    seed_analysis(db, "bob", last_reply_date=NOW)
    seed_analysis(db, "ann", last_reply_date=NOW)
    seed_extracted(
        db, "bob", fullName="Bob Ray", occupation="Billing Manager at Acme",
        miniProfile={"firstName": "Bob", "lastName": "Ray", "headline": "Billing Manager at Acme"},
    )
    seed_extracted(
        db, "ann", fullName="Ann Lee",
        miniProfile={"firstName": "Ann", "lastName": "Lee", "headline": "Owner, Lee Pathology", "avatar": "x"},
    )

    rows = {row["doc_id"]: row for row in contacts.list_contacts(db, SETTINGS, NOW)}

    assert rows["bob"]["headline"] == "Billing Manager at Acme"
    assert rows["ann"]["headline"] == "Owner, Lee Pathology"
    assert contacts.get_contact(db, SETTINGS, "ann")["headline"] == "Owner, Lee Pathology"


# --- list_contacts(): profile_url fallback -----------------------------------


def test_profile_url_falls_back_to_the_linkedin_slug_url():
    db = FakeFirestore()
    seed_analysis(db, "jane-doe-123", last_reply_date=NOW)

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert rows[0]["profile_url"] == "https://www.linkedin.com/in/jane-doe-123"


# --- list_contacts(): sort order --------------------------------------------


def test_list_contacts_sorts_by_most_recent_activity_neither_last():
    db = FakeFirestore()
    day1, day2, day3, day4 = (datetime(2026, 9, d, tzinfo=UTC) for d in (1, 2, 3, 4))
    # Shared `pipeline_stage` so the server query is `stage`, and a missing
    # `last_reply_date` does not exclude a candidate the way the default
    # order_by("last_reply_date") branch would.
    seed_analysis(db, "reply-newest", pipeline_stage="prospect", last_reply_date=day3, last_sent_date=day1)
    seed_analysis(db, "sent-newest", pipeline_stage="prospect", last_sent_date=day4)
    seed_analysis(db, "reply-only", pipeline_stage="prospect", last_reply_date=day2)
    seed_analysis(db, "neither", pipeline_stage="prospect")

    rows = contacts.list_contacts(db, SETTINGS, NOW, stage="prospect")

    assert [row["doc_id"] for row in rows] == ["sent-newest", "reply-newest", "reply-only", "neither"]


# --- list_contacts(): since as a local-midnight bound ------------------------


def test_since_is_local_midnight_in_settings_tz_not_utc_midnight():
    """Asia/Kolkata is UTC+05:30, so local midnight of 2026-09-05 is
    2026-09-04T18:30:00Z. A reply 30 minutes on either side of that instant
    proves the bound is the LOCAL midnight, not a UTC one -- a UTC-midnight
    implementation would place both replies on the same side.
    """
    db = FakeFirestore()
    seed_analysis(db, "just-after", last_reply_date=datetime(2026, 9, 4, 19, 0, tzinfo=UTC))
    seed_analysis(db, "just-before", last_reply_date=datetime(2026, 9, 4, 18, 0, tzinfo=UTC))

    rows = contacts.list_contacts(db, SETTINGS, NOW, since=date(2026, 9, 5))

    assert [row["doc_id"] for row in rows] == ["just-after"]


def test_since_accepts_an_iso_date_string():
    db = FakeFirestore()
    seed_analysis(db, "recent", last_reply_date=datetime(2026, 9, 6, tzinfo=UTC))

    rows = contacts.list_contacts(db, SETTINGS, NOW, since="2026-09-05")

    assert [row["doc_id"] for row in rows] == ["recent"]


def test_since_with_an_unparseable_string_raises_value_error():
    """The MCP tool layer, not this module, is on the hook for turning this
    into `{"ok": false, ...}` -- contract §4's never-raise rule binds tools,
    not `contacts.py`'s plain helpers.
    """
    db = FakeFirestore()

    with pytest.raises(ValueError):
        contacts.list_contacts(db, SETTINGS, NOW, since="not-a-date")


# --- list_contacts(): limit clamp -------------------------------------------


def test_limit_below_one_is_clamped_to_one():
    db = FakeFirestore()
    seed_analysis(db, "a", last_reply_date=datetime(2026, 9, 1, tzinfo=UTC))
    seed_analysis(db, "b", last_reply_date=datetime(2026, 9, 2, tzinfo=UTC))

    rows = contacts.list_contacts(db, SETTINGS, NOW, limit=0)

    assert len(rows) == 1


def test_limit_above_100_is_clamped_to_100():
    db = FakeFirestore()
    for i in range(105):
        seed_analysis(db, f"c{i:03d}", pipeline_stage="prospect", last_reply_date=NOW - timedelta(days=i))

    rows = contacts.list_contacts(db, SETTINGS, NOW, stage="prospect", limit=1000)

    assert len(rows) == 100


# --- list_contacts(): never leaks personal fields ---------------------------


def test_list_contacts_rows_never_carry_email_phone_or_summary_keys():
    db = FakeFirestore()
    seed_analysis(
        db, "a", last_reply_date=NOW, email1="jane@example.com", email2="alt@example.com",
        summary="x" * 100,
    )
    seed_extracted(db, "a", email="jane@example.com", phoneNumbers=["+15551234567"], fullName="Jane Doe")

    rows = contacts.list_contacts(db, SETTINGS, NOW)

    assert len(rows) == 1
    leaked = [key for key in rows[0] if key.lower().startswith(("email", "phone"))]
    assert leaked == []
    assert "summary" not in rows[0]


# --- contact_report() --------------------------------------------------------


def _report_ids(report):
    return [row[0] for row in report["rows"]]


def test_contact_report_filters_combine():
    db = FakeFirestore()
    seed_analysis(db, "match", industry="RCM", handling="manual", pipeline_stage="lead")
    seed_analysis(db, "wrong-industry", industry="Hospital", handling="manual", pipeline_stage="lead")
    seed_analysis(db, "wrong-handling", industry="RCM", pipeline_stage="lead")
    seed_analysis(db, "wrong-stage", industry="RCM", handling="manual", pipeline_stage="prospect")

    report = contacts.contact_report(
        db, SETTINGS, categories=["RCM", "Pathology"], handling=["manual"], stages=["lead"],
    )

    assert _report_ids(report) == ["match"]
    assert report["total"] == 1


def test_contact_report_none_matches_a_blank_or_missing_field():
    db = FakeFirestore()
    seed_analysis(db, "missing")
    seed_analysis(db, "blank", industry="", handling=" ", pipeline_stage="")
    seed_analysis(db, "set", industry="RCM", handling="exclude", pipeline_stage="lead")

    report = contacts.contact_report(db, SETTINGS, categories=["none"], handling=["none"], stages=["none"])

    assert sorted(_report_ids(report)) == ["blank", "missing"]


def test_contact_report_handling_matches_after_trimming_and_lowercasing():
    db = FakeFirestore()
    seed_analysis(db, "a", handling=" Exclude ")

    report = contacts.contact_report(db, SETTINGS, handling=["exclude"])

    assert _report_ids(report) == ["a"]
    assert report["rows"][0][3] == "exclude"


def test_contact_report_sorts_by_activity_then_doc_id_and_pages_with_offset():
    db = FakeFirestore()
    seed_analysis(db, "b-idle")
    seed_analysis(db, "a-idle")
    seed_analysis(db, "sent", last_sent_date=NOW - timedelta(days=1))
    seed_analysis(db, "replied", last_reply_date=NOW)

    first = contacts.contact_report(db, SETTINGS, limit=3)
    second = contacts.contact_report(db, SETTINGS, offset=3, limit=3)

    assert _report_ids(first) == ["replied", "sent", "a-idle"]
    assert (first["total"], first["offset"], first["next_offset"]) == (4, 0, 3)
    assert _report_ids(second) == ["b-idle"]
    assert (second["total"], second["offset"], second["next_offset"]) == (4, 3, None)


def test_contact_report_date_connected_comes_from_the_fetch_queue():
    db = FakeFirestore()
    seed_analysis(db, "new", last_reply_date=NOW)
    seed_analysis(db, "old")
    db.collection("fetch_queue").document("new").set({"connected_at": datetime(2026, 9, 1, 3, 0, tzinfo=UTC)})

    report = contacts.contact_report(db, SETTINGS)

    by_id = {row[0]: row for row in report["rows"]}
    assert by_id["new"][5] == "2026-09-01T08:30:00+05:30"
    assert by_id["old"][5] is None


def test_contact_report_date_connected_falls_back_to_linkedin_helper():
    db = FakeFirestore()
    helper_ms = int(datetime(2020, 6, 22, 15, 1, 13, tzinfo=UTC).timestamp() * 1000)
    seed_analysis(db, "helper")
    seed_analysis(db, "queued")
    seed_analysis(db, "text")
    seed_extracted(db, "helper", connect={"connectedAt": helper_ms, "connectedAtISO": "2020-06-22T15:01:13.000Z"})
    seed_extracted(db, "queued", connect={"connectedAt": helper_ms})
    seed_extracted(db, "text", connect={"connectedAt": "2020-06-22T15:01:13.000Z"})
    db.collection("fetch_queue").document("queued").set({"connected_at": datetime(2026, 9, 1, 3, 0, tzinfo=UTC)})

    report = contacts.contact_report(db, SETTINGS)

    by_id = {row[0]: row for row in report["rows"]}
    assert by_id["helper"][5] == "2020-06-22T20:31:13+05:30"
    assert by_id["queued"][5] == "2026-09-01T08:30:00+05:30"
    assert by_id["text"][5] is None


def test_contact_report_row_holds_the_eight_report_columns_in_order():
    db = FakeFirestore()
    seed_analysis(
        db, "jane", firstName="Jane", lastName="Doe", industry="RCM", handling="manual",
        pipeline_stage="prospect", last_sent_date=datetime(2026, 9, 2, tzinfo=UTC),
        last_reply_date=datetime(2026, 9, 3, tzinfo=UTC), email1="jane@example.com", summary="x" * 100,
    )

    report = contacts.contact_report(db, SETTINGS)

    assert report["columns"] == [
        "doc_id", "name", "category", "handling", "pipeline_stage",
        "date_connected", "last_sent_date", "last_received_date",
    ]
    assert report["rows"] == [[
        "jane", "Jane Doe", "RCM", "manual", "prospect",
        None, "2026-09-02T05:30:00+05:30", "2026-09-03T05:30:00+05:30",
    ]]


def test_contact_report_name_falls_back_to_extracted_full_name():
    db = FakeFirestore()
    seed_analysis(db, "new-contact", industry="RCM")
    seed_extracted(db, "new-contact", fullName="Sam Lee")

    report = contacts.contact_report(db, SETTINGS)

    assert report["rows"][0][1] == "Sam Lee"


def test_contact_report_counts_appear_on_the_first_page_only_naming_every_requested_value():
    db = FakeFirestore()
    seed_analysis(db, "a", industry="RCM", pipeline_stage="lead")
    seed_analysis(db, "b", industry="RCM")

    first = contacts.contact_report(db, SETTINGS, categories=["RCM", "Pathlogy"], limit=1)
    second = contacts.contact_report(db, SETTINGS, categories=["RCM", "Pathlogy"], offset=1, limit=1)

    assert first["counts"] == {
        "by_category": {"RCM": 2, "Pathlogy": 0},
        "by_stage": {"lead": 1, "none": 1},
        "by_handling": {"none": 2},
    }
    assert "counts" not in second


def test_report_filter_reads_all_a_single_value_and_a_list():
    assert contacts.report_filter("All", "categories") is None
    assert contacts.report_filter(["all"], "categories") is None
    assert contacts.report_filter("RCM", "categories") == ["RCM"]
    assert contacts.report_filter(["Lead", "NONE"], "pipeline_stage", allowed=contacts.REPORT_STAGES) == [
        "lead", "none",
    ]


@pytest.mark.parametrize("value, checked", [(["hot"], True), ([], False), ([" "], False)])
def test_report_filter_refuses_an_unknown_value_or_an_empty_list(value, checked):
    with pytest.raises(ValueError):
        contacts.report_filter(value, "pipeline_stage", allowed=contacts.REPORT_STAGES if checked else None)


@pytest.mark.parametrize("offset, limit", [(-1, 10), (0, 0), (0, 501)])
def test_contact_report_refuses_an_offset_or_limit_out_of_range(offset, limit):
    with pytest.raises(ValueError):
        contacts.contact_report(FakeFirestore(), SETTINGS, offset=offset, limit=limit)


# --- get_contact() -----------------------------------------------------------


def test_get_contact_returns_none_for_a_missing_document():
    db = FakeFirestore()

    assert contacts.get_contact(db, SETTINGS, "missing") is None


def test_get_contact_includes_the_row_fields_plus_the_extra_ones():
    db = FakeFirestore()
    seed_analysis(
        db, "a", firstName="Jane", lastName="Doe", industry="Pathology",
        pipeline_stage="lead", pipeline_reason="asked for a demo",
        pipeline_classified_at=datetime(2026, 9, 1, tzinfo=UTC),
        intro_sent_at=datetime(2026, 8, 1, tzinfo=UTC),
        summary="short summary",
    )
    seed_extracted(db, "a", occupation="VP")

    contact = contacts.get_contact(db, SETTINGS, "a")

    assert contact["doc_id"] == "a"
    assert contact["name"] == "Jane Doe"
    assert contact["headline"] == "VP"
    assert contact["stage"] == "lead"
    assert contact["summary"] == "short summary"
    assert contact["summary_truncated"] is False
    assert contact["pipeline_classified_at"] is not None
    assert contact["intro_sent_at"] is not None
    assert contact["queue"] == []


def test_get_contact_truncates_summary_to_4000_chars_unless_full():
    db = FakeFirestore()
    long_summary = "x" * 5000
    seed_analysis(db, "a", summary=long_summary)

    default = contacts.get_contact(db, SETTINGS, "a")
    full = contacts.get_contact(db, SETTINGS, "a", full=True)

    assert len(default["summary"]) == 4000
    assert default["summary_truncated"] is True
    assert full["summary"] == long_summary
    assert full["summary_truncated"] is False


def test_get_contact_includes_up_to_10_queue_items_newest_first():
    db = FakeFirestore()
    seed_analysis(db, "a")
    for i in range(12):
        queue.enqueue(
            db, f"agent:a:{i:02d}", {"contact_doc_id": "a", "kind": "follow_up", "text": f"msg {i}"},
            require_approval=False, now=NOW + timedelta(minutes=i),
        )

    contact = contacts.get_contact(db, SETTINGS, "a")

    assert len(contact["queue"]) == 10
    assert contact["queue"][0]["text"] == "msg 11"  # newest created_at first
    assert set(contact["queue"][0]) == {"id", "kind", "status", "due_at", "created_by", "text", "tags"}


def test_get_contact_never_carries_email_phone_or_extra_extracted_fields():
    db = FakeFirestore()
    seed_analysis(db, "a", email1="jane@example.com", summary="hi")
    seed_extracted(db, "a", email="jane@example.com", phoneNumbers=["+1"], fullName="Jane Doe")

    contact = contacts.get_contact(db, SETTINGS, "a")

    leaked = [key for key in contact if key.lower().startswith(("email", "phone"))]
    assert leaked == []


# --- get_conversation() -------------------------------------------------------


def test_get_conversation_returns_none_when_there_is_no_readable_message():
    db = FakeFirestore()

    assert contacts.get_conversation(db, "a") is None


def test_get_conversation_returns_the_full_shape():
    db = FakeFirestore()
    seed_message(
        db, "m1", contact_doc_id="a", chat_id="chat-1", is_sender=0,
        timestamp=datetime(2026, 9, 1, 10, 0, tzinfo=UTC), text="hello there",
    )
    seed_message(
        db, "m2", contact_doc_id="a", chat_id="chat-1", is_sender=1,
        timestamp=datetime(2026, 9, 1, 11, 0, tzinfo=UTC), text="hi, thanks for connecting",
    )

    conversation = contacts.get_conversation(db, "a")

    assert conversation["doc_id"] == "a"
    assert "hello there" in conversation["transcript"]
    assert conversation["truncated"] is False
    assert conversation["message_count"] == 2
    assert conversation["inbound_total"] == 1
    assert conversation["newest_inbound_date"] == "2026-09-01T10:00:00+00:00"
    assert conversation["chat_ids"] == ["chat-1"]


def test_get_conversation_chat_ids_are_distinct_and_sorted():
    db = FakeFirestore()
    seed_message(
        db, "m1", contact_doc_id="a", chat_id="chat-b", is_sender=0,
        timestamp=datetime(2026, 9, 1, tzinfo=UTC), text="first",
    )
    seed_message(
        db, "m2", contact_doc_id="a", chat_id="chat-a", is_sender=0,
        timestamp=datetime(2026, 9, 2, tzinfo=UTC), text="second",
    )
    seed_message(
        db, "m3", contact_doc_id="a", chat_id="chat-b", is_sender=0,
        timestamp=datetime(2026, 9, 3, tzinfo=UTC), text="third",
    )

    conversation = contacts.get_conversation(db, "a")

    assert conversation["chat_ids"] == ["chat-a", "chat-b"]


def test_get_conversation_truncates_to_the_last_max_chars_keeping_the_newest():
    db = FakeFirestore()
    seed_message(
        db, "m1", contact_doc_id="a", chat_id="c", is_sender=0,
        timestamp=datetime(2026, 9, 1, tzinfo=UTC), text="a" * 200,
    )
    seed_message(
        db, "m2", contact_doc_id="a", chat_id="c", is_sender=1,
        timestamp=datetime(2026, 9, 2, tzinfo=UTC), text="b" * 200,
    )

    full = contacts.get_conversation(db, "a", max_chars=100000)
    clipped = contacts.get_conversation(db, "a", max_chars=50)

    assert clipped["truncated"] is True
    assert clipped["transcript"] == full["transcript"][-50:]
    assert clipped["transcript"].endswith("b" * 50)


def seed_mail(db, mail_id, people, *, is_sender=0, sender=(), text="hello", at=NOW, **fields):
    """One stored email, as `emails.store` writes it."""
    db.collection("communications").document(mail_id).set({
        "channel": "email", "contact_doc_ids": list(people), "from_doc_ids": list(sender), "from_name": None,
        "is_sender": is_sender, "timestamp": at, "text": text, **fields,
    })


def test_an_email_contact_has_a_conversation_and_no_chat_ids():
    db = FakeFirestore()
    seed_mail(db, "mail.1", ["email.deb-00000"], sender=["email.deb-00000"], chat_id="thread-1")

    conversation = contacts.get_conversation(db, "email.deb-00000")

    assert conversation["transcript"] == "2026-09-10 Them (email): hello"
    assert conversation["chat_ids"] == []
    assert (conversation["message_count"], conversation["inbound_total"]) == (1, 1)


def test_get_conversation_counts_each_channel():
    db = FakeFirestore()
    seed_message(db, "m1", contact_doc_id="a", chat_id="c", is_sender=0, timestamp=NOW, text="hi")
    seed_mail(db, "mail.1", ["a"], is_sender=1)
    seed_mail(db, "mail.2", ["a"], sender=["a"])

    conversation = contacts.get_conversation(db, "a")

    assert conversation["channels"] == {"linkedin": 1, "email": 2}
    assert "entries" not in conversation
    assert len(contacts.conversation(db, "a")["entries"]) == 3


# --- people who are not on LinkedIn, and each person's details --------------------

DEB = "email.debbie-fisher-neyhard-7f3a2"

#: `analysis.tracker` as `tracker.read` stores it.
TRACKER = {
    "sheet_url": "https://claude.ai/sheet/1", "company": "Acme Pathology", "status": "Replied",
    "next_step": "Send pricing", "follow_up_on": "2026-09-14", "emails": ["third@x.com"],
}


@pytest.mark.parametrize(("value", "address"), [
    (" Ann.Lee@X.com ", "ann.lee@x.com"), ("mailto:ann@x.com", "ann@x.com"), ("a@x.com, b@x.com", None),
    ("ann at x.com", None), ("ann", None), ("a@b@c.com", None), ("Ann <ann@x.com>", None), ("", None), (None, None),
])
def test_one_address_is_trimmed_and_lower_case(value, address):
    assert contacts.clean_address(value) == address


def test_add_person_creates_an_email_contact():
    db = FakeFirestore()

    doc_id = contacts.add_person(
        db, name="Debbie Fisher-Neyhard", email="DFN@Acme.com", stage="lead", company="Acme Pathology",
        classification={"industry": "Pathology"}, details={"next_step": "Send pricing"}, now=NOW,
    )

    assert re.fullmatch(r"email\.debbie-fisher-neyhard-[0-9a-f]{5}", doc_id)
    stored = db.collection("analysis").document(doc_id).get().to_dict()
    assert (stored["firstName"], stored["lastName"], stored["email1"]) == ("Debbie", "Fisher-Neyhard", "dfn@acme.com")
    assert (stored["pipeline_stage"], stored["pipeline_reason"]) == ("lead", "set by hand")
    assert stored["hand_set"] == ["industry", "pipeline_stage"]
    assert (stored["company"], stored["next_step"]) == ("Acme Pathology", "Send pricing")


@pytest.mark.parametrize("fields", [
    {"email1": "Ann@X.com"}, {"email2": "ann@x.com"}, {"tracker": {**TRACKER, "emails": ["ann@x.com"]}, "tracker_read_at": NOW},
])
def test_add_person_refuses_an_address_already_on_a_contact(fields):
    db = FakeFirestore()
    seed_analysis(db, "ann", **fields)

    with pytest.raises(contacts.AddressTaken) as error:
        contacts.add_person(db, name="Ann Lee", email="ann@x.com", stage="lead", now=NOW)

    assert error.value.doc_ids == ["ann"]
    assert [document.id for document in db.collection("analysis").stream()] == ["ann"]


@pytest.mark.parametrize(("changes", "field"), [
    ({"stage": "maybe"}, "pipeline_stage"), ({"email": "ann"}, "email"), ({"name": "  "}, "name"),
    ({"classification": {"industry": "Bakery"}}, "industry"), ({"details": {"next_step": "x" * 121}}, "next_step"),
])
def test_a_bad_value_creates_nobody(changes, field):
    db = FakeFirestore()

    with pytest.raises(ValueError, match=f"^{field}$"):
        contacts.add_person(db, **{"name": "Ann Lee", "email": "ann@x.com", "stage": "lead", "now": NOW, **changes})

    assert list(db.collection("analysis").stream()) == []


def test_details_are_set_and_cleared():
    db = FakeFirestore()
    seed_analysis(db, "a", firstName="Ann", next_step="Call")

    contacts.update_details(db, "a", {"next_step": " Send pricing ", "notes": " Knows Bob\nLikes email ", "company": ""})

    stored = db.collection("analysis").document("a").get().to_dict()
    assert stored == {
        "firstName": "Ann", "next_step": "Send pricing", "notes": "Knows Bob\nLikes email", "company": None,
    }
    assert contacts.follow_up(stored)["source"] == "app"
    assert contacts.follow_up({"firstName": "Ann"})["source"] is None
    assert contacts.update_details(db, "ghost", {"notes": "x"}) is None


@pytest.mark.parametrize("day", ["2026-9-4", "20260904", "2026-02-30", "tomorrow"])
def test_only_a_whole_iso_date_is_a_day(day):
    with pytest.raises(ValueError):
        contacts.clean_day(day)


@pytest.mark.parametrize(("field", "value"), [("next_step", "x" * 121), ("follow_up_on", "2026-09-14")])
def test_a_note_over_120_characters_or_a_date_changes_nothing(field, value):
    db = FakeFirestore()
    seed_analysis(db, "a", notes="old")
    assert contacts.clean_details({"next_step": f" {'x' * 120} "}) == {"next_step": "x" * 120}

    with pytest.raises(ValueError, match=f"^{field}$"):
        contacts.update_details(db, "a", {"notes": "new", field: value})

    assert db.collection("analysis").document("a").get().to_dict() == {"notes": "old"}


def test_the_trackers_step_wins_and_is_not_edited_here():
    db = FakeFirestore()
    seed_analysis(db, "a", next_step="Old step", tracker=TRACKER, tracker_read_at=NOW)

    found = contacts.follow_up(db.collection("analysis").document("a").get().to_dict())
    assert found == {
        "next_step": "Send pricing", "follow_up_on": "2026-09-14", "source": "tracker", "status": "Replied",
        "read_at": NOW, "sheet_url": "https://claude.ai/sheet/1",
    }
    with pytest.raises(contacts.InTracker) as error:
        contacts.update_details(db, "a", {"next_step": "Mine", "notes": "x"})
    assert error.value.sheet_url == "https://claude.ai/sheet/1"
    assert "notes" not in db.collection("analysis").document("a").get().to_dict()

    contacts.update_details(db, "a", {"notes": "x", "company": "Acme"})
    assert contacts.get_contact(db, SETTINGS, "a")["notes"] == "x"


def test_a_contact_shows_their_company_and_next_step():
    db = FakeFirestore()
    seed_analysis(
        db, "a", pipeline_stage="lead", company="Acme", notes="Knows Bob", tracker=TRACKER, tracker_read_at=NOW,
    )

    [row] = contacts.list_contacts(db, SETTINGS, NOW, stage="lead")
    contact = contacts.get_contact(db, SETTINGS, "a")

    for shown in (row, contact):
        assert (shown["company"], shown["next_step"], shown["follow_up_on"]) == ("Acme", "Send pricing", "2026-09-14")
    assert (contact["notes"], contact["follow_up_source"], contact["tracker_status"]) == ("Knows Bob", "tracker", "Replied")
    assert contact["tracker_read_at"] == "2026-09-10T17:30:00+05:30"


def test_no_row_holds_an_address_or_the_tracker_copy():
    db = FakeFirestore()
    seed_analysis(db, DEB, pipeline_stage="lead", email1="deb@x.com", tracker=TRACKER, tracker_read_at=NOW)

    rows = [*contacts.list_contacts(db, SETTINGS, NOW, stage="lead"), contacts.get_contact(db, SETTINGS, DEB)]

    assert "@" not in repr(rows) and not [row for row in rows if "tracker" in row]


def test_an_email_contact_has_no_linkedin_link():
    db = FakeFirestore()
    seed_analysis(db, DEB, pipeline_stage="lead")

    assert contacts.list_contacts(db, SETTINGS, NOW, stage="lead")[0]["profile_url"] is None
    assert contacts.get_contact(db, SETTINGS, DEB)["profile_url"] is None


def test_needs_touch_stays_the_linkedin_rule():
    db = FakeFirestore()
    seed_analysis(db, DEB, pipeline_stage="prospect")
    seed_mail(db, "mail.1", [DEB], is_sender=1, at=NOW - timedelta(days=60))

    assert contacts.list_contacts(db, SETTINGS, NOW, needs_touch=True) == []
    assert [row["doc_id"] for row in contacts.list_contacts(db, SETTINGS, NOW, stage="prospect")] == [DEB]


def test_no_list_leaves_out_or_buries_a_contact_by_email():
    """The limit is a page of the most recently active, on every channel."""
    db = FakeFirestore()
    for n in range(3):
        seed_analysis(db, f"li-{n}", pipeline_stage="lead", last_reply_date=NOW - timedelta(days=n + 5), last_sent_date=NOW - timedelta(days=9))
    seed_analysis(db, DEB, pipeline_stage="lead", industry="Pathology")
    seed_analysis(db, "quiet", pipeline_stage="lead")
    seed_mail(db, "mail.1", [DEB, "gone"], sender=[DEB], at=NOW - timedelta(days=2))
    seed_mail(db, "mail.2", ["quiet"], is_sender=1, at=NOW - timedelta(days=1))

    def listed(**filters):
        return [row["doc_id"] for row in contacts.list_contacts(db, SETTINGS, NOW, **filters)]

    assert listed() == ["quiet", DEB, "li-0", "li-1", "li-2"]
    assert listed(limit=2) == listed(limit=2, stage="lead") == ["quiet", DEB]
    since = (NOW - timedelta(days=6)).date()
    assert listed(since=since) == listed(since=since, stage="lead") == [DEB, "li-0", "li-1"]  # who wrote
    [row] = contacts.list_contacts(db, SETTINGS, NOW, industry="Pathology")
    assert row["last_talked_at"] == "2026-09-08T17:30:00+05:30"
    assert "last_talked_at" not in contacts.list_contacts(db, SETTINGS, NOW)[2]


def test_a_stage_set_by_hand_is_keyed_on_the_newest_word_of_any_channel():
    db = FakeFirestore()
    seed_analysis(db, "a")
    seed_mail(db, "mail.1", ["a"], sender=["a"], text="Yes", at=NOW)
    written = contacts.update_fields(db, "a", {"pipeline_stage": "lead"}, NOW)
    assert written["update"]["pipeline_message_id"] == "mail.1"


# --- calls and meetings ----------------------------------------------------------


def log(db, doc_id="a", channel="call", day=date(2026, 9, 9), note="Wants a demo"):
    return contacts.log_communication(db, doc_id, channel, day, note, created_by="ME", tz=SETTINGS.tz, now=NOW)


def test_a_logged_call_is_in_the_conversation():
    db = FakeFirestore()
    seed_analysis(db, "a")

    entry_id = log(db, note=" Wants a demo\nin May ")

    assert re.fullmatch(r"log\.[0-9a-f]{32}", entry_id)
    assert db.collection("communications").document(entry_id).get().to_dict() == {
        "channel": "call", "contact_doc_ids": ["a"], "is_sender": None, "text": "Wants a demo\nin May",
        "timestamp": datetime(2026, 9, 9, 6, 30, tzinfo=UTC), "created_by": "ME", "created_at": NOW,
    }
    assert contacts.get_conversation(db, "a")["transcript"] == "2026-09-09 Note (call): Wants a demo in May"
    assert log(db, "ghost") is None


def test_a_call_logged_today_is_stored_at_the_time_it_is_logged():
    """At noon it could come before their message of this morning, or in the future."""
    db = FakeFirestore()
    seed_analysis(db, "a")
    entry_id = log(db, day=date(2026, 9, 10))
    assert db.collection("communications").document(entry_id).get().to_dict()["timestamp"] == NOW


@pytest.mark.parametrize(("bad", "field"), [
    ({"channel": "email"}, "channel"), ({"day": date(2026, 9, 11)}, "date"), ({"note": " "}, "note"),
])
def test_a_bad_call_is_not_logged(bad, field):
    db = FakeFirestore()
    seed_analysis(db, "a")
    with pytest.raises(ValueError, match=f"^{field}$"):
        log(db, **bad)
    assert list(db.collection("communications").stream()) == []


def test_only_a_logged_entry_of_this_contact_can_be_removed():
    db = FakeFirestore()
    seed_analysis(db, "a")
    seed_analysis(db, "b")
    seed_mail(db, "mail.1", ["a"])
    mine, theirs = log(db), log(db, "b")

    assert [contacts.remove_logged(db, "a", entry_id) for entry_id in (theirs, "mail.1", "nothing", mine)] == [
        False, False, False, True,
    ]
    assert {document.id for document in db.collection("communications").stream()} == {"mail.1", theirs}


# --- list_contacts(opened_document=...): who opened a document -------------------


def seed_open(db, doc_id, at, name="Recovr_One_Pager.pdf"):
    """A sublink for `doc_id` with one counted open at `at`."""
    db.collection("document_links").document(f"link-{doc_id}").set({
        "document": f"marketing/{name}", "kind": "custom", "doc_id": doc_id, "label": None, "created_by": "mcp",
        "created_at": at - timedelta(days=1), "opens": 1, "bot_requests": 0, "first_open_at": at, "last_open_at": at,
    })


def test_opened_document_lists_who_opened_and_did_not_reply():
    db = FakeFirestore()
    opened = NOW - timedelta(days=1)
    before, after = opened - timedelta(days=2), opened + timedelta(hours=1)
    seed_analysis(db, "a", pipeline_stage="lead", last_sent_date=before)  # any stage, no wait
    seed_analysis(db, "b", firstName="Bea")  # never messaged on LinkedIn: emailed only
    seed_analysis(db, "c", last_sent_date=before, last_reply_date=after)  # replied after the open
    seed_analysis(db, "d", last_sent_date=before, handling="exclude")  # held back
    seed_analysis(db, "e", last_sent_date=before)  # a message already queued
    seed_analysis(db, "f", last_sent_date=after)  # messaged after the open
    db.collection(queue.QUEUE_COLLECTION).document("q-e").set({"status": queue.PENDING, "contact_doc_id": "e"})
    for doc_id in "acdef":
        seed_open(db, doc_id, opened)
    seed_open(db, "b", opened + timedelta(minutes=30))

    rows = contacts.list_contacts(db, SETTINGS, NOW, opened_document=True)

    assert [row["doc_id"] for row in rows] == ["b", "a"]  # newest open first
    assert rows[1]["last_opened_document"] == "Recovr_One_Pager.pdf"


def test_rows_carry_the_last_document_open_only_when_there_is_one():
    db = FakeFirestore()
    seed_analysis(db, "a", last_reply_date=NOW - timedelta(days=3))
    seed_analysis(db, "z", last_reply_date=NOW - timedelta(days=2))
    seed_open(db, "a", NOW - timedelta(days=1))

    rows = {row["doc_id"]: row for row in contacts.list_contacts(db, SETTINGS, NOW)}

    assert rows["a"]["last_opened_document"] == "Recovr_One_Pager.pdf"
    assert rows["a"]["last_document_open_at"] == "2026-09-09T17:30:00+05:30"
    assert "last_opened_document" not in rows["z"] and "last_document_open_at" not in rows["z"]
