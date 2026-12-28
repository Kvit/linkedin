"""Tests for `linkedinmcp.steps`, the five process steps the MCP tools start
as jobs. Each is called directly with a `monitor.Job`, on a `FakeFirestore`
and the stub LinkedIn client; the monitor's own behaviour is
`test_monitor.py`'s.

A few tests per step, on what the design promises: a dry run spends nothing
(no profile view, no Gemini call, no write), the settings narrow a run, and
the day's intro cap holds across the daily job and a person's run.
"""

from datetime import UTC, datetime, timedelta

import pytest

import pipeline
import profiles
from linkedinmcp import clients, fetch_queue, jobs, monitor, queue, reply_check, state, steps
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_unipile import (
    FakeUnipile,
    make_settings,
    profile,
    relation,
    seed_contact,
    seed_item,
    seed_message,
    store_snapshot,
    write_template,
)

NOW = datetime(2026, 9, 11, 14, 0, 0, tzinfo=UTC)

TEMPLATE = "Thanks for connecting! I help labs recover denied claims with AI.\nHappy to stay in touch.\n"

LONG_SUMMARY = "Director of revenue cycle at a regional pathology group, running billing and denials."


def make_job(db, settings, step, params, client=None) -> monitor.Job:
    """A claimed job: its run document `running`, as `monitor.claim` leaves
    it, so the step's reports are accepted."""
    db.collection("runs").document(f"{step}:1").set({"job": step, "status": "running"})
    return monitor.Job(
        id=f"{step}:1", step=step, params=params, db=db, settings=settings,
        state=state.RuntimeState(db, clock=lambda: NOW), now=NOW, _client=client,
    )


def full_profile(slug: str):
    """A complete profile whose summary is well over `SUMMARY_MIN_LEN`."""
    return profile(
        slug,
        f"ACoAA-{slug}",
        first_name="Pat",
        last_name="Doe",
        headline="Director of Revenue Cycle at Coastal Pathology Associates",
        summary="I run billing, coding and denial management for a regional pathology group.",
        work_experience=[{"position": "Director of Revenue Cycle", "company": "Coastal Pathology", "start": "3/1/2019"}],
    )


@pytest.fixture
def db():
    return FakeFirestore(clock=lambda: NOW)


@pytest.fixture
def no_gemini(monkeypatch):
    """Fail the test if anything builds a Gemini client or classifies."""

    def refuse(*args, **kwargs):
        raise AssertionError("Gemini was called")

    monkeypatch.setattr(clients, "gemini_client", refuse)
    monkeypatch.setattr(profiles, "classify_profile", refuse)


# =============================================================================
# get_contacts
# =============================================================================


def test_a_dry_get_contacts_lists_the_new_connections_and_views_no_profile(db, tmp_path):
    db.collection("extracted").document("stored").set({"summary": LONG_SUMMARY})
    client = FakeUnipile(relations=[
        relation("fresh", "ACoAAFresh", NOW - timedelta(days=2), first="Fay", last="Resh"),
        relation("stored", "ACoAAStored", NOW - timedelta(days=1)),
        relation("old", "ACoAAOld", NOW - timedelta(days=40)),
    ])

    result = steps.get_contacts(make_job(
        db, make_settings(tmp_path), "get_contacts", {"days": 14, "max_profiles": 5, "dry_run": True}, client,
    ))

    assert result["new_connections"] == 1
    assert [(row["doc_id"], row["name"]) for row in result["connections"]] == [("fresh", "Fay Resh")]
    assert result["would_fetch"] == 1
    assert client.users.profile_calls == []
    assert list(db.collection("fetch_queue").stream()) == []


def test_get_contacts_stores_up_to_max_profiles_paced_and_leaves_them_unclassified(db, tmp_path, monkeypatch, no_gemini):
    sleeps: list[float] = []
    monkeypatch.setattr(steps, "_sleep", sleeps.append)
    slugs = ("ann", "bob", "cy")
    client = FakeUnipile(relations=[relation(slug, f"ACoAA-{slug}", NOW - timedelta(days=n + 1)) for n, slug in enumerate(slugs)])
    for slug in slugs:
        client.users.profiles[slug] = full_profile(slug)

    result = steps.get_contacts(make_job(
        db, make_settings(tmp_path), "get_contacts", {"days": 14, "max_profiles": 2, "dry_run": False}, client,
    ))

    assert result["fetch_enqueued"] == 3
    assert result["stored_slugs"] == ["ann", "bob"] and "connections" not in result  # the listing is the dry run's
    assert [call[0] for call in client.users.profile_calls] == ["ann", "bob"]
    assert db.collection("extracted").document("ann").get().exists
    assert not db.collection("analysis").document("ann").get().exists
    assert result["fetch_queue"]["queued"] == 1
    assert len(sleeps) == 1 and steps.FETCH_GAP_MIN_SECONDS <= sleeps[0] <= steps.FETCH_GAP_MAX_SECONDS
    assert state.RuntimeState(db, clock=lambda: NOW).read().get("tick_lease_owner") is None


def test_get_contacts_fetches_only_the_connections_it_listed_so_the_dry_run_matches(db, tmp_path, monkeypatch, no_gemini):
    """`days` narrows what is fetched, not only what is queued: a 2018
    connection already waiting in the fetch queue is left for the tick, and
    one whose profile came back too short is not fetched again -- so the dry
    run's `would_fetch` is what the live run fetches."""
    monkeypatch.setattr(steps, "_sleep", lambda seconds: None)
    old = datetime(2018, 5, 1, tzinfo=UTC)
    fetch_queue.enqueue(db, "old-conn", provider_id="ACoAA-old-conn", name="Old Conn", connected_at=old, now=NOW)
    fetch_queue.enqueue(
        db, "was-short", provider_id="ACoAA-was-short", name="Was Short", connected_at=NOW - timedelta(days=3), now=NOW,
    )
    fetch_queue.mark(db, "was-short", fetch_queue.SHORT, NOW)
    client = FakeUnipile(relations=[
        relation("old-conn", "ACoAA-old-conn", old),
        relation("was-short", "ACoAA-was-short", NOW - timedelta(days=3)),
        relation("fresh", "ACoAA-fresh", NOW - timedelta(days=2)),
    ])
    for slug in ("old-conn", "was-short", "fresh"):
        client.users.profiles[slug] = full_profile(slug)
    settings = make_settings(tmp_path)
    params = {"days": 14, "max_profiles": 5}

    dry = steps.get_contacts(make_job(db, settings, "get_contacts", {**params, "dry_run": True}, client))
    live = steps.get_contacts(make_job(db, settings, "get_contacts", {**params, "dry_run": False}, client))

    assert (dry["new_connections"], dry["would_fetch"]) == (2, 1)
    assert [row["doc_id"] for row in live["fetched"]] == ["fresh"]
    assert [call[0] for call in client.users.profile_calls] == ["fresh"]
    assert fetch_queue.get(db, "old-conn")["status"] == fetch_queue.QUEUED


def test_get_contacts_closes_queued_records_whose_profile_is_already_stored(db, tmp_path, monkeypatch, no_gemini):
    """A profile stored outside this step leaves its queue record `queued`,
    and no listed connection holds it: the step marks it `stored` itself,
    with no profile view. A dry run only counts it."""
    monkeypatch.setattr(steps, "_sleep", lambda seconds: None)
    old = NOW - timedelta(days=60)
    for slug in ("stored", "waiting"):
        fetch_queue.enqueue(db, slug, provider_id=f"ACoAA-{slug}", name=slug, connected_at=old, now=NOW)
    db.collection("extracted").document("stored").set({"summary": LONG_SUMMARY})
    client = FakeUnipile(relations=[relation("stored", "ACoAA-stored", old)])
    settings = make_settings(tmp_path)
    params = {"days": 0, "max_profiles": 5}

    dry = steps.get_contacts(make_job(db, settings, "get_contacts", {**params, "dry_run": True}, client))
    assert dry["already_stored"] == 1
    assert fetch_queue.get(db, "stored")["status"] == fetch_queue.QUEUED

    live = steps.get_contacts(make_job(db, settings, "get_contacts", {**params, "dry_run": False}, client))
    assert live["already_stored"] == 1
    assert fetch_queue.get(db, "stored")["status"] == fetch_queue.STORED
    assert fetch_queue.get(db, "waiting")["status"] == fetch_queue.QUEUED
    assert client.users.profile_calls == []


# =============================================================================
# classify_contacts
# =============================================================================


def test_classify_contacts_classifies_only_unclassified_recent_profiles(db, tmp_path, monkeypatch):
    for doc_id, days_ago in (("new", 1), ("done", 1), ("stale", 30)):
        db.collection("extracted").document(doc_id).set({
            "summary": LONG_SUMMARY, "fullName": f"{doc_id.title()} Doe", "created_at": NOW - timedelta(days=days_ago),
        })
    seed_contact(db, "done", industry="RCM", function="Finance", seniority="VP")
    summaries: list[str] = []
    monkeypatch.setattr(clients, "gemini_client", lambda: "gemini")
    monkeypatch.setattr(profiles, "classify_profile", lambda client, summary: summaries.append(summary) or (
        profiles.ProfileAnalysis(industry="Pathology", function="Operations", seniority="Director")
    ))
    settings = make_settings(tmp_path)

    dry = steps.classify_contacts(make_job(db, settings, "classify_contacts", {"days": 14, "dry_run": True}))
    assert (dry["would_classify"], [row["doc_id"] for row in dry["contacts"]], summaries) == (1, ["new"], [])

    result = steps.classify_contacts(make_job(db, settings, "classify_contacts", {"days": 14, "dry_run": False}))

    assert result["classified"] == 1
    assert result["contacts"] == [{
        "doc_id": "new", "name": "New Doe", "outcome": "classified",
        "industry": "Pathology", "function": "Operations", "seniority": "Director", "target": True,
    }]
    stored = db.collection("analysis").document("new").get().to_dict()
    assert (stored["industry"], stored["function"], stored["seniority"]) == ("Pathology", "Operations", "Director")
    assert db.collection("analysis").document("done").get().to_dict()["industry"] == "RCM"


# =============================================================================
# classify_stages
# =============================================================================


def test_a_dry_classify_stages_plans_the_new_replies_without_calling_gemini(db, tmp_path, no_gemini):
    seed_contact(db, "lee", industry="RCM", function="Finance", seniority="VP")
    seed_message(db, "m1", "lee", is_sender=1, timestamp=NOW - timedelta(days=3), text="Hi Lee")
    seed_message(db, "m2", "lee", is_sender=0, timestamp=NOW - timedelta(days=1), text="Tell me more")

    result = steps.classify_stages(make_job(db, make_settings(tmp_path), "classify_stages", {"dry_run": True}))

    assert result["would_classify"] == 1 and result["would_check"] == 1
    assert [row["doc_id"] for row in result["contacts"]] == ["lee"]
    assert db.collection("analysis").document("lee").get().to_dict().get("pipeline_stage") is None


def seed_email(db, mail_id, doc_id, at, text):
    """One stored email from this contact, as `emails.store` writes it."""
    db.collection("communications").document(mail_id).set({
        "channel": "email", "contact_doc_ids": [doc_id], "from_doc_ids": [doc_id], "is_sender": 0, "timestamp": at, "text": text,
    })


def test_a_dry_classify_stages_lists_a_person_who_wrote_by_email(db, tmp_path, no_gemini):
    seed_contact(db, "lee")
    seed_email(db, "mail.1", "lee", NOW - timedelta(days=1), "What does it cost?")

    result = steps.classify_stages(make_job(db, make_settings(tmp_path), "classify_stages", {"dry_run": True}))

    assert [row["doc_id"] for row in result["contacts"]] == ["lee"]


def test_classify_stages_reads_an_email_and_alerts_a_new_lead(db, tmp_path, monkeypatch):
    read, alerts = [], []

    async def judge(client, contact, transcript, **kwargs):
        read.append(transcript)
        return pipeline.PipelineAnalysis(stage="lead", reason="asked what it costs")

    async def waits(client, contact, transcript):
        return reply_check.ReplyCheck(reply="needed", waiting_for="the price")

    monkeypatch.setattr(clients, "gemini_client", lambda: object())
    monkeypatch.setattr(pipeline, "classify_conversation", judge)
    monkeypatch.setattr(reply_check, "judge", waits)
    monkeypatch.setattr(jobs, "_alert_new_leads", lambda db, rows, now: alerts.extend(rows) or len(rows))
    seed_contact(db, "lee", pipeline_stage="prospect")
    seed_message(db, "m1", "lee", is_sender=1, timestamp=NOW - timedelta(days=3), text="Hi Lee")
    seed_email(db, "mail.1", "lee", NOW - timedelta(days=1), "What does it cost?")

    result = steps.classify_stages(make_job(db, make_settings(tmp_path), "classify_stages", {"dry_run": False}))

    assert (result["classified"], result["new_leads"], [row["doc_id"] for row in alerts]) == (1, 1, ["lee"])
    assert len(read) == 1 and "Them (email): What does it cost?" in read[0] and "Me (LinkedIn): Hi Lee" in read[0]
    stored = db.collection("analysis").document("lee").get().to_dict()
    assert (stored["pipeline_stage"], stored["pipeline_message_id"]) == ("lead", "mail.1")
    assert (stored["reply_verdict"], stored["reply_message_id"]) == ("needed", "mail.1")
    assert result["replies_checked"] == {"needed": 1, "optional": 0, "none": 0, "failed": 0}


# =============================================================================
# send_intro
# =============================================================================


def test_send_intro_queues_new_target_connections_within_the_days_and_the_days_cap(db, tmp_path):
    write_template(tmp_path, TEMPLATE)
    for slug in ("new1", "new2", "old"):
        seed_contact(db, slug, industry="RCM", seniority="Director")
    seed_contact(db, "lab", industry="Pathology", seniority="Staff")
    client = FakeUnipile(relations=[
        relation("new1", "ACoAANew1", NOW - timedelta(days=1)),
        relation("new2", "ACoAANew2", NOW - timedelta(days=2)),
        relation("old", "ACoAAOld", NOW - timedelta(days=40)),
        relation("lab", "ACoAALab", NOW - timedelta(days=1)),
    ])
    # Queued earlier today, by the daily job: one of the day's two.
    seed_item(db, "intro:earlier", "earlier", now=NOW - timedelta(hours=1), kind="intro", created_by="daily")
    settings = make_settings(tmp_path, intro_daily_cap=2)

    result = steps.send_intro(make_job(
        db, settings, "send_intro", {"days": 14, "industries": ["RCM"], "dry_run": False}, client,
    ))

    assert result["cap"] == {"per_day": 2, "used_today": 1, "remaining": 1}
    assert result["not_new"] == 1
    assert result["queued"] == 1
    assert [row["doc_id"] for row in result["intros"]] == ["new1"]
    item = queue.get(db, "intro:new1")
    assert (item["kind"], item["created_by"], item["text"]) == ("intro", "tool", TEMPLATE.strip())
    assert result["sender"] == {"sends_paused_until": None, "writes_blocked": False, "require_approval": False}


def test_a_dry_send_intro_queues_nothing(db, tmp_path):
    write_template(tmp_path, TEMPLATE)
    seed_contact(db, "new1", industry="RCM", seniority="Director")
    client = FakeUnipile(relations=[relation("new1", "ACoAANew1", NOW - timedelta(days=1))])

    result = steps.send_intro(make_job(db, make_settings(tmp_path), "send_intro", {"dry_run": True}, client))

    assert (result["would_queue"], [row["doc_id"] for row in result["intros"]]) == (1, ["new1"])
    assert list(db.collection("outreach_queue").stream()) == []


def test_send_intro_says_when_writes_are_blocked(db, tmp_path):
    write_template(tmp_path, TEMPLATE)
    job = make_job(db, make_settings(tmp_path), "send_intro", {"dry_run": True}, FakeUnipile())
    job.state.block_writes("LinkedIn restricted the account")

    assert steps.send_intro(job)["sender"]["writes_blocked"] is True


# =============================================================================
# send_messages
# =============================================================================

INTRO = "Thanks for connecting! I help labs recover denied claims with AI."


class FakeTime:
    """`steps._sleep` and `steps._monotonic`: every sleep is recorded and
    moves the monotonic clock on by its length."""

    def __init__(self):
        self.elapsed = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds


@pytest.fixture
def fake_time(monkeypatch) -> FakeTime:
    fake = FakeTime()
    monkeypatch.setattr(steps, "_sleep", fake.sleep)
    monkeypatch.setattr(steps, "_monotonic", fake.monotonic)
    return fake


def intro_due(db, doc_id, *, hours_ago, due_at=None) -> str:
    """An intro every guard passes, queued `hours_ago` hours before `NOW`."""
    seed_contact(db, doc_id, industry="RCM", firstName=doc_id.title())
    queue_id = f"intro:{doc_id}"
    seed_item(
        db, queue_id, doc_id, kind="intro", now=NOW - timedelta(hours=hours_ago), chat_id=None,
        provider_id=f"ACoAA{doc_id}", text=INTRO, due_at=due_at,
    )
    return queue_id


def send_job(db, tmp_path, client, **params):
    return make_job(db, make_settings(tmp_path), "send_messages", {"dry_run": False, **params}, client)


def test_send_messages_sends_every_due_message_one_gap_apart_and_leaves_what_is_not_due(db, tmp_path, fake_time):
    client = FakeUnipile()
    first, second, third = (intro_due(db, slug, hours_ago=hours) for slug, hours in (("ann", 3), ("bob", 2), ("cy", 1)))
    later = intro_due(db, "dee", hours_ago=1, due_at=NOW + timedelta(days=1))

    result = steps.send_messages(send_job(db, tmp_path, client, frequency=2))

    assert [attempt[1] for attempt in client.messaging.attempts] == [("ACoAAann",), ("ACoAAbob",), ("ACoAAcy",)]
    assert [queue.get(db, queue_id)["status"] for queue_id in (first, second, third)] == [queue.SENT] * 3
    assert queue.get(db, later)["status"] == queue.APPROVED
    assert fake_time.sleeps == [30.0, 30.0]
    assert (result["sent"], result["stopped"]) == (3, "idle")
    assert [row["queue_id"] for row in result["messages"]] == [first, second, third]
    assert state.RuntimeState(db, clock=lambda: NOW).read().get("tick_lease_owner") is None


def test_send_messages_stops_at_its_limit(db, tmp_path, fake_time):
    client = FakeUnipile()
    queued = [intro_due(db, slug, hours_ago=hours) for slug, hours in (("ann", 3), ("bob", 2), ("cy", 1))]

    result = steps.send_messages(send_job(db, tmp_path, client, limit=2))

    assert (result["sent"], result["stopped"]) == (2, "limit")
    assert queue.get(db, queued[2])["status"] == queue.APPROVED
    assert fake_time.sleeps == [60.0]


def test_send_messages_sends_nothing_while_sends_are_paused(db, tmp_path, fake_time):
    client = FakeUnipile()
    queue_id = intro_due(db, "ann", hours_ago=1)
    job = send_job(db, tmp_path, client)
    job.state.pause_sends(NOW + timedelta(hours=1), "paused by user")

    result = steps.send_messages(job)

    assert (result["sent"], result["stopped"]) == (0, "sends_paused")
    assert client.messaging.attempts == []
    assert queue.get(db, queue_id)["status"] == queue.APPROVED


def test_send_messages_stops_at_a_send_whose_outcome_is_unknown(db, tmp_path, fake_time):
    client = FakeUnipile()
    first = intro_due(db, "ann", hours_ago=2)
    second = intro_due(db, "bob", hours_ago=1)
    client.messaging.send_error = RuntimeError("unexpected")

    result = steps.send_messages(send_job(db, tmp_path, client))

    assert len(client.messaging.attempts) == 1
    assert (queue.get(db, first)["status"], queue.get(db, second)["status"]) == (queue.UNKNOWN, queue.APPROVED)
    assert (result["sent"], result["stopped"], result["error"]) == (0, "unknown", "RuntimeError")


def test_send_messages_near_its_time_limit_starts_the_next_job_with_what_is_left(db, tmp_path, fake_time, monkeypatch):
    """One message every ten minutes: sends at 0, 600 and 1,200 s; a fourth
    wait would end past 1,800 s less the margin, so the job starts its
    successor with the rest of the limit instead."""
    launched: list[tuple] = []

    def launch(db, step, params, settings, now, *, created_by, successor_of):
        launched.append((step, params, created_by, successor_of))
        return {"ok": True, "job_id": "send_messages:2", "status": "queued"}

    monkeypatch.setattr(monitor, "launch", launch)
    client = FakeUnipile()
    for n in range(5):
        intro_due(db, f"c{n}", hours_ago=5 - n)
    job = send_job(db, tmp_path, client, frequency=0.1, limit=50)

    result = steps.send_messages(job)

    assert len(client.messaging.attempts) == 3
    assert (result["sent"], result["stopped"], result["next_job_id"]) == (3, "handed_over", "send_messages:2")
    assert launched == [
        ("send_messages", {"frequency": 0.1, "limit": 47, "dry_run": False, "include_manual": False}, job.id, job.id)
    ]
    assert max(fake_time.sleeps) <= steps.HEARTBEAT_SECONDS


def test_send_messages_reports_a_manual_item_deferred_to_tomorrow(db, tmp_path, fake_time):
    seed_contact(db, "pat", firstName="Pat")
    seed_message(db, "pat-today", "pat", is_sender=1, timestamp=NOW - timedelta(hours=1), chat_id="chat-pat")
    queue.approve_manual(db, "manual:pat:t1", {"contact_doc_id": "pat", "text": "Hi Pat", "chat_id": "chat-pat"}, NOW - timedelta(hours=2))

    result = steps.send_messages(send_job(db, tmp_path, FakeUnipile(), include_manual=True))

    assert (result["sent"], result["deferred"], result["stopped"]) == (0, 1, "idle")


def test_send_messages_leaves_approved_manual_items_unless_asked(db, tmp_path, fake_time):
    client = FakeUnipile()
    intro = intro_due(db, "ann", hours_ago=2)
    seed_contact(db, "pat", firstName="Pat")
    queue.approve_manual(
        db, "manual:pat:t1", {"contact_doc_id": "pat", "text": "Hi Pat", "provider_id": "ACoAApat"}, NOW - timedelta(hours=1)
    )

    first = steps.send_messages(send_job(db, tmp_path, client))
    assert (first["sent"], first["skipped"], first["include_manual"]) == (1, 0, False)
    assert (queue.get(db, intro)["status"], queue.get(db, "manual:pat:t1")["status"]) == (queue.SENT, queue.APPROVED)

    second = steps.send_messages(send_job(db, tmp_path, client, include_manual=True))
    assert (second["sent"], second["include_manual"]) == (1, True)
    assert queue.get(db, "manual:pat:t1")["status"] == queue.SENT


def test_a_handover_keeps_include_manual(db, tmp_path, fake_time, monkeypatch):
    launched: list[dict] = []

    def launch(db, step, params, settings, now, *, created_by, successor_of):
        launched.append(params)
        return {"ok": True, "job_id": "send_messages:2", "status": "queued"}

    monkeypatch.setattr(monitor, "launch", launch)
    for n in range(5):
        intro_due(db, f"c{n}", hours_ago=5 - n)

    steps.send_messages(send_job(db, tmp_path, FakeUnipile(), frequency=0.1, include_manual=True))

    assert launched[0]["include_manual"] is True


def test_a_dry_send_messages_lists_who_would_be_sent_and_writes_nothing(db, tmp_path, fake_time):
    client = FakeUnipile()
    intro_due(db, "ann", hours_ago=2)
    intro_due(db, "bob", hours_ago=1)
    job = make_job(db, make_settings(tmp_path), "send_messages", {"limit": 1}, client)
    before = store_snapshot(db)

    result = steps.send_messages(job)

    assert result["dry_run"] is True
    assert [row["queue_id"] for row in result["would_send"]] == ["intro:ann"]
    assert client.messaging.attempts == []
    assert fake_time.sleeps == []
    assert store_snapshot(db) == before


# =============================================================================
# sync_messages
# =============================================================================


def test_sync_messages_classifies_new_replies_only_on_a_real_run(db, tmp_path, monkeypatch):
    calls: list[tuple] = []

    def fake_sync(db, client, now, *, dry_run, classify, beat):
        calls.append((dry_run, classify))
        beat("staging new replies")
        return {"written": 0}

    monkeypatch.setattr(jobs, "_sync", fake_sync)
    settings = make_settings(tmp_path)

    steps.sync_messages(make_job(db, settings, "sync_messages", {"dry_run": False}, FakeUnipile()))
    steps.sync_messages(make_job(db, settings, "sync_messages", {"dry_run": True}, FakeUnipile()))
    steps.sync_messages(make_job(db, settings, "sync_messages", {"classify": False, "dry_run": False}, FakeUnipile()))

    assert calls == [(False, jobs.default_classify), (True, None), (False, None)]
