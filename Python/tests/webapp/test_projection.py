"""`webapp.projection`: one frame from `analysis`, `extracted`, `fetch_queue`
and `messages`, filtered, searched, sorted, paged and counted in polars.
Firestore is `FakeFirestore`; dates are the real `DatetimeWithNanoseconds`
the client returns."""

from datetime import UTC, datetime

import polars as pl
from google.api_core.datetime_helpers import DatetimeWithNanoseconds

from tests.linkedinmcp.fake_firestore import FakeFirestore
from webapp import projection


def _when(day):
    return DatetimeWithNanoseconds(2026, 9, day, 12, 0, tzinfo=UTC)


ANN_CONNECTED = datetime(2020, 6, 22, 15, 1, 13, tzinfo=UTC)


def _message(db, message_id, contact, is_sender, day, text):
    db.collection("messages").document(message_id).set({
        "contact_doc_id": contact, "chat_id": f"chat-{contact}", "is_sender": is_sender, "timestamp": _when(day), "text": text,
    })


def _db():
    db = FakeFirestore()
    analysis = db.collection("analysis")
    analysis.document("ann").set({
        "firstName": "Ann", "lastName": "Lee", "industry": "Pathology", "function": "Executive",
        "seniority": "Owner", "pipeline_stage": "lead", "sent_total": 2, "replied_total": 1,
        "last_sent_date": _when(1), "last_reply_date": _when(3), "handling": " Manual ",
        "summary": "NEVER LOADED", "email1": "ann@example.com",
    })
    analysis.document("bob").set({"industry": "RCM", "seniority": "Staff", "sent_total": 1, "last_sent_date": _when(2)})
    analysis.document("cat").set({})
    extracted = db.collection("extracted")
    # A profile fetched through Unipile carries `occupation`; a LinkedIn Helper
    # document carries the headline inside `miniProfile`, and may carry the
    # connection date in `connect`, in milliseconds.
    extracted.document("bob").set({"fullName": "Bob Ray", "occupation": "Billing Manager at Acme"})
    extracted.document("ann").set({
        "fullName": "Ann Lee", "miniProfile": {"headline": "Owner, Lee Pathology", "avatar": "x"},
        "connect": {"connectedAt": int(ANN_CONNECTED.timestamp() * 1000), "connectedAtISO": "2020-06-22T15:01:13.000Z"},
    })
    extracted.document("zed").set({"fullName": "Not In Analysis"})
    db.collection("fetch_queue").document("bob").set({"connected_at": DatetimeWithNanoseconds(2026, 8, 20, 15, 0, tzinfo=UTC)})
    _message(db, "m1", "ann", 1, 1, "Hello Ann")
    _message(db, "m2", "bob", 1, 2, "Hello Bob")
    _message(db, "m3", "ann", 0, 3, "Tell me more")
    return db


def test_load_frame_joins_names_and_never_loads_summary_or_email():
    frame = projection.load_frame(_db())
    assert frame.height == 3
    rows = {row["doc_id"]: row for row in frame.to_dicts()}
    assert rows["ann"]["name"] == "Ann Lee"
    assert rows["bob"]["name"] == "Bob Ray"
    assert rows["bob"]["headline"] == "Billing Manager at Acme"
    assert rows["ann"]["headline"] == "Owner, Lee Pathology"
    assert rows["cat"]["name"] is None and rows["cat"]["headline"] is None
    assert "miniProfile" not in frame.columns
    assert "summary" not in frame.columns and "email1" not in frame.columns
    assert rows["ann"]["activity_at"] == datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
    assert frame.schema["last_sent_date"] == pl.Datetime("us", "UTC")


def test_the_note_is_the_trackers_for_a_person_in_it_and_no_address_is_loaded():
    db = _db()
    analysis = db.collection("analysis")
    analysis.document("ann").set({
        "next_step": "Older note", "tracker": {"next_step": "Send the BAA", "emails": ["ann@tracker.example"]},
    }, merge=True)
    analysis.document("bob").set({"next_step": "Send pricing"}, merge=True)
    analysis.document("cat").set({"next_step": "Older note", "tracker": {"next_step": None, "status": "To do"}}, merge=True)
    frame = projection.load_frame(db)
    assert {row["doc_id"]: row["next_step"] for row in frame.to_dicts()} == {"ann": "Send the BAA", "bob": "Send pricing", "cat": None}
    assert "tracker" not in frame.columns and "ann@tracker.example" not in str(frame.to_dicts())


def test_load_frame_reads_connection_dates_and_messages_received():
    rows = {row["doc_id"]: row for row in projection.load_frame(_db()).to_dicts()}
    assert rows["ann"]["connected_at"] == ANN_CONNECTED  # LinkedIn Helper's `connect.connectedAt`
    assert rows["bob"]["connected_at"] == datetime(2026, 8, 20, 15, 0, tzinfo=UTC)  # `fetch_queue.connected_at`
    assert rows["cat"]["connected_at"] is None
    assert [rows[doc_id]["inbound_total"] for doc_id in ("ann", "bob", "cat")] == [1, 0, 0]
    assert rows["ann"]["last_received_at"] == datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
    assert [rows[doc_id]["needs_answer"] for doc_id in ("ann", "bob", "cat")] == [True, False, False]


def test_needs_answer_is_who_wrote_last_by_readable_messages():
    db = _db()
    _message(db, "m5", "ann", 1, 4, "Here is more")  # we answered Ann
    db.collection("analysis").document("dee").set({"industry": "RCM"})
    _message(db, "m6", "dee", 0, 5, "Can we talk?")
    _message(db, "m7", "dee", 1, 6, "")  # blank, and an event: neither answers her
    db.collection("messages").document("m8").set({
        "contact_doc_id": "dee", "chat_id": "chat-dee", "is_sender": 1, "timestamp": _when(7), "text": "joined", "is_event": 1,
    })
    for doc_id, stage in (("eve", "prospect"), ("fay", "soft_no")):
        db.collection("analysis").document(doc_id).set({"pipeline_stage": stage})
        _message(db, f"m-{doc_id}", doc_id, 0, 8, "Hello?")
    frame = projection.load_frame(db)
    rows = {row["doc_id"]: row for row in frame.to_dicts()}
    assert rows["ann"]["needs_answer"] is False and rows["dee"]["needs_answer"] is True
    assert rows["fay"]["needs_answer"] is True  # she wrote last, but the view leaves out her stage
    page, total = projection.query(frame, filters=projection.Filters(view="needs_answer"), sort="last_received_at")
    assert page["doc_id"].to_list() == ["eve", "dee"] and total == 2  # prospect, and no stage


def test_need_my_answer_shows_who_waits_and_who_is_not_checked_yet():
    db = FakeFirestore()
    seen = {"reply_waiting_for": "", "pipeline_stage": "lead"}
    for number, (doc_id, fields) in enumerate({
        "needed": {"reply_verdict": "needed", "reply_message_id": "m-needed"},
        "optional": {"reply_verdict": "optional", "reply_message_id": "m-optional"},
        "none": {"reply_verdict": "none", "reply_message_id": "m-none"},
        "unchecked": {},
        "wrote-again": {"reply_verdict": "none", "reply_message_id": "older", "reply_dismissed_id": "older"},
        "dismissed": {"reply_verdict": "needed", "reply_message_id": "m-dismissed", "reply_dismissed_id": "m-dismissed"},
        "excluded": {"reply_verdict": "needed", "reply_message_id": "m-excluded", "handling": "exclude"},
        "declined": {"reply_verdict": "needed", "reply_message_id": "m-declined", "pipeline_stage": "soft_no"},
    }.items(), 1):
        db.collection("analysis").document(doc_id).set(seen | fields)
        _message(db, f"m-{doc_id}", doc_id, 0, number, "Hello?")
    frame = projection.load_frame(db)

    def shown(**params):
        filters = projection.Filters.from_params({"view": "needs_answer", **params}, projection.choices(frame))
        return projection.query(frame, filters=filters, sort="last_received_at")[0]["doc_id"].to_list(), filters.params()

    assert shown() == (["excluded", "wrote-again", "unchecked", "needed"], {"view": "needs_answer"})
    assert shown(reply="nope") == shown()
    assert shown(reply="optional") == (["optional"], {"view": "needs_answer", "reply": "optional"})
    everybody = ["excluded", "dismissed", "wrote-again", "unchecked", "none", "optional", "needed"]
    assert shown(reply="all") == (everybody, {"view": "needs_answer", "reply": "all"})


def _other(db, entry_id, contact, day, *, channel="email", wrote=False, is_sender=0):
    """An email, a call or a meeting of `contact`; `wrote` when it is an email from them."""
    db.collection("communications").document(entry_id).set({
        "channel": channel, "contact_doc_ids": [contact], "from_doc_ids": [contact] if wrote else [],
        "is_sender": is_sender if channel == "email" else None, "timestamp": _when(day), "text": "Hello",
    })


def _row(db, doc_id):
    return projection.contact_row(projection.load_frame(db), doc_id)


def test_an_answer_by_email_ends_need_my_answer():
    db = _db()
    assert _row(db, "ann")["needs_answer"] is True
    _other(db, "mail.1", "ann", 4, is_sender=1)
    assert _row(db, "ann")["needs_answer"] is False


def test_an_email_from_them_starts_it():
    db = _db()
    _other(db, "mail.1", "bob", 1, wrote=True)
    assert _row(db, "bob")["needs_answer"] is False  # before our message
    _other(db, "mail.2", "bob", 5, wrote=True)
    row = _row(db, "bob")
    assert (row["needs_answer"], row["inbound_total"], row["last_received_at"]) == (True, 2, _when(5))
    _other(db, "mail.3", "cat", 6)  # somebody else wrote it, with Cat in copy
    assert _row(db, "cat")["needs_answer"] is False


def test_a_logged_call_after_their_message_ends_it():
    db = _db()
    _other(db, "log.1", "ann", 4, channel="call")
    assert _row(db, "ann")["needs_answer"] is False


def test_an_email_or_a_call_moves_a_contact_up_the_list():
    db = _db()
    _other(db, "log.1", "cat", 9, channel="call")
    page, _total = projection.query(projection.load_frame(db))
    assert page["doc_id"].to_list() == ["cat", "ann", "bob"]


def test_a_patched_row_keeps_what_was_not_patched_and_works_out_its_dates():
    db = _db()
    contacts = projection.Contacts(lambda: db)
    contacts.rebuild()
    contacts.patch("bob", company="Acme", last_talked_at=_when(8))
    row = projection.contact_row(contacts.frame, "bob")
    assert (row["name"], row["company"], row["activity_at"]) == ("Bob Ray", "Acme", _when(8))


def test_a_wrong_typed_value_is_dropped_not_fatal():
    """Notebooks write `analysis` too: a string date, a float count or a NaN
    name must not stop the whole frame from building."""
    db = _db()
    db.collection("analysis").document("dan").set({
        "firstName": float("nan"), "last_sent_date": "2026-09-11T10:00:00Z", "sent_total": 2.0, "hand_set": "industry",
    })
    db.collection("extracted").document("dan").set({"connect": {"connectedAt": "2020-06-22"}})
    rows = {row["doc_id"]: row for row in projection.load_frame(db).to_dicts()}
    assert rows["dan"]["firstName"] is None
    assert rows["dan"]["last_sent_date"] is None
    assert rows["dan"]["sent_total"] == 2
    assert rows["dan"]["hand_set"] is None
    assert rows["dan"]["connected_at"] is None


def test_query_searches_name_and_headline_case_insensitively_and_pages():
    frame = projection.load_frame(_db())
    page, total = projection.query(frame, q="billing")
    assert total == 1 and page["doc_id"].to_list() == ["bob"]
    page, total = projection.query(frame, q="ANN")
    assert page["doc_id"].to_list() == ["ann"]
    page, total = projection.query(frame, q="lee pathology")
    assert page["doc_id"].to_list() == ["ann"]
    page, total = projection.query(frame, per_page=2, page=2)
    assert total == 3 and page.height == 1


def test_query_sorts_newest_activity_first_by_default_with_nulls_last():
    frame = projection.load_frame(_db())
    page, _total = projection.query(frame)
    assert page["doc_id"].to_list() == ["ann", "bob", "cat"]
    page, _total = projection.query(frame, sort="industry", descending=False)
    assert page["doc_id"].to_list() == ["ann", "bob", "cat"]
    page, _total = projection.query(frame, sort="industry", descending=True)
    assert page["doc_id"].to_list() == ["bob", "ann", "cat"]


def test_query_falls_back_to_activity_for_an_unknown_sort_column():
    frame = projection.load_frame(_db())
    page, _total = projection.query(frame, sort="email1")
    assert page["doc_id"].to_list() == ["ann", "bob", "cat"]


def test_counts_name_the_unset_value_none_and_normalize_handling():
    frame = projection.load_frame(_db())
    assert projection.counts(frame, "industry") == [("Pathology", 1), ("RCM", 1), ("none", 1)]  # ties in ASCII order
    assert projection.counts(frame, "handling") == [("none", 2), ("manual", 1)]


def test_filters_narrow_by_value_by_none_and_by_messages_sent_and_received():
    db = _db()
    # Dee wrote first and was never answered: a message from her, and the
    # zero tallies `messages_sync` writes for that.
    db.collection("analysis").document("dee").set({"industry": "RCM", "sent_total": 0, "replied_total": 0})
    _message(db, "m4", "dee", 0, 5, "Can we talk?")
    frame = projection.load_frame(db)

    def ids(**chosen):
        page, _total = projection.query(frame, filters=projection.Filters(**chosen))
        return set(page["doc_id"].to_list())

    assert ids(industry=("RCM",)) == {"bob", "dee"}
    assert ids(industry=("RCM", "Pathology")) == {"ann", "bob", "dee"}  # any of the chosen values
    assert ids(industry=("none",)) == {"cat"}
    assert ids(handling=("manual",)) == {"ann"}  # stored as " Manual "
    assert ids(stage=("lead",)) == {"ann"}
    assert ids(industry=("RCM",), seniority=("Staff",)) == {"bob"}
    assert ids(sent=True) == {"ann", "bob"}
    assert ids(sent=False) == {"cat", "dee"}  # no `sent_total`, or 0
    assert ids(received=True) == {"ann", "dee"}  # Dee wrote to us, though her `replied_total` is 0
    assert ids(received=False) == {"bob", "cat"}
    assert ids(sent=False, received=False) == {"cat"}


def test_filters_from_a_query_string_ignore_values_the_data_does_not_hold():
    known = projection.choices(projection.load_frame(_db()))
    assert known["industry"] == ["Pathology", "RCM", "none"]
    assert known["handling"] == ["none", "manual"]
    filters = projection.Filters.from_params({"industry": "RCM", "stage": "nope", "received": "no", "sent": "maybe"}, known)
    assert filters == projection.Filters(industry=("RCM",), received=False)
    assert filters.params() == {"industry": ["RCM"], "received": "no"}
    filters = projection.Filters.from_params({"view": "needs_answer"}, known)
    assert filters.view == "needs_answer" and filters.params() == {"view": "needs_answer"}
    assert projection.Filters.from_params({"view": "nope"}, known).view is None


def test_contact_row_finds_one_contact():
    frame = projection.load_frame(_db())
    assert projection.contact_row(frame, "bob")["headline"] == "Billing Manager at Acme"
    assert projection.contact_row(frame, "nobody") is None
    assert projection.contact_row(None, "bob") is None


def test_contacts_holds_the_frame_and_the_build_time():
    db = _db()
    contacts = projection.Contacts(lambda: db)
    assert contacts.frame is None and contacts.built_at is None
    contacts.rebuild()
    assert contacts.frame.height == 3
    assert contacts.built_at is not None
