"""The contacts webapp with made-up people, to look at and to click through.

`uvicorn --factory tests.webapp.demo:app` (the command is in
`webapp/README.md`). Nothing here reaches a real service: Firestore is
`FakeFirestore`, LinkedIn `FakeUnipile`, the bucket `FakeStorage`, and Gemini and
the outreach service are stand-ins that say so. What you change is kept in
memory and gone when the demo stops.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pipeline
from linkedinmcp import clients, contacts, emails, tracker
from linkedinmcp.settings import OutreachSettings
from tests.linkedinmcp.fake_firestore import FakeFirestore
from tests.linkedinmcp.fake_storage import FakeStorage
from tests.linkedinmcp.fake_unipile import FakeUnipile, chat, provider_id_of, seed_contact, seed_message
from webapp import app as webapp_app, compose, projection, routine
from webapp.settings import WebappSettings

ME = "you@example.com"
TZ = "America/Chicago"
SHEET = "https://claude.ai/"


def _fill(db, now: datetime) -> None:
    def ago(days: float) -> datetime:
        return now - timedelta(days=days)

    def said(doc_id: str, *lines: tuple[float, int, str]) -> None:
        """LinkedIn messages: how many days ago, 1 for ours, the text."""
        for number, (days, ours, text) in enumerate(lines, 1):
            seed_message(db, f"{doc_id}-{number}", doc_id, is_sender=ours, timestamp=ago(days), chat_id=f"chat-{doc_id}", text=text)
        for ours, date, total in ((1, "last_sent_date", "sent_total"), (0, "last_reply_date", "replied_total")):
            times = [ago(days) for days, by_us, _text in lines if by_us == ours]
            if times:
                db.collection("analysis").document(doc_id).set({date: max(times), total: len(times)}, merge=True)

    def headline(doc_id: str, text: str) -> None:
        db.collection("extracted").document(doc_id).set({"miniProfile": {"headline": text}})

    # On LinkedIn only: they wrote last.
    seed_contact(
        db, "maya-torres-demo", firstName="Maya", lastName="Torres", industry="Pathology", function="Operations",
        seniority="Director", pipeline_stage="prospect", pipeline_reason="Thanked us for connecting.",
        summary="Director of Revenue Cycle at a made-up pathology group.",
    )
    headline("maya-torres-demo", "Director of Revenue Cycle, Harborview Pathology (made up)")
    said("maya-torres-demo", (12, 1, "Thanks for connecting, Maya."), (2, 0, "Happy to be connected.\nWhat do you do about bundling denials?"))

    # On both channels, with a call and a next step.
    seed_contact(
        db, "daniel-cho-demo", firstName="Daniel", lastName="Cho", industry="Laboratory", function="Executive",
        seniority="C-Level", pipeline_stage="lead", pipeline_reason="Asked what it costs.", email1="daniel@cholabs.example",
        company="Cho Labs", pipeline_classified_at=ago(20), next_step="Send the pricing for two payers",
        follow_up_on=ago(-3).date().isoformat(), notes="Prefers email. Two sites, one billing team.",
    )
    headline("daniel-cho-demo", "CEO at Cho Labs (made up)")
    said("daniel-cho-demo", (30, 1, "Thanks for connecting, Daniel."), (28, 0, "Likewise. What does it cost?"),
         (27, 1, "It depends on the claim volume. Could you email me the monthly count?"))

    # In the tracker Sheet, on LinkedIn and by email.
    seed_contact(
        db, "robert-klein-demo", firstName="Robert", lastName="Klein", industry="RCM", function="Executive", seniority="Owner",
        pipeline_stage="lead", pipeline_reason="Asked for a demo.", pipeline_classified_at=ago(20),
    )
    headline("robert-klein-demo", "Owner, Klein Medical Billing (made up)")
    said("robert-klein-demo", (40, 1, "Thanks for connecting, Robert."), (38, 0, "Show me how it works."))

    seed_contact(db, "sam-field-demo", firstName="Sam", lastName="Field", industry="Pathology", seniority="Staff", handling="exclude")
    headline("sam-field-demo", "Lab technician (made up)")
    said("sam-field-demo", (60, 1, "Thanks for connecting, Sam."))
    seed_contact(db, "lena-ortiz-demo", firstName="Lena", lastName="Ortiz", industry="Hospital", seniority="VP", pipeline_stage="soft_no")
    headline("lena-ortiz-demo", "VP Revenue Cycle, Mercy (made up)")
    said("lena-ortiz-demo", (50, 1, "Thanks for connecting, Lena."), (45, 0, "Not this year, our budget is closed."))

    # A draft on the Suggested page.
    db.collection("activity").document("maya-torres-demo").set({
        "doc_id": "maya-torres-demo", "name": "Maya Torres", "updated_at": ago(0.5), "last_activity": ago(3),
        "suggested_message": "Hi Maya, your post on bundling denials matches what we see. Which payer sends you the most?",
        "suggested_message_updated_at": ago(0.4),
        "posts": [{"date": ago(3), "text": "Bundling denials doubled for us this quarter. (made up)", "share_url": None,
                   "author": "Maya Torres", "is_repost": False}],
        "comments": [], "reactions": [], "profile_changes": [], "errors": [],
    })

    # Not on LinkedIn: email only.
    priya = contacts.add_person(
        db, name="Priya Nair", email="priya@nairpath.example", stage="lead", company="Nair Pathology",
        classification={"industry": "Pathology", "seniority": "Owner"}, details={"next_step": "Call about the BAA"}, now=ago(20),
    )
    tracker.read(db, [tracker.Entry(
        name="Robert Klein", company="Klein Medical Billing", doc_id="robert-klein-demo", status="Demo done",
        next_step="Send the BAA for signature", follow_up_on=ago(-1).date().isoformat(), emails=["robert@kleinbilling.example"],
    )], sheet_url=SHEET, complete=False, dry_run=False, now=ago(0.2))

    def email(number: int, days: float, sender: str, to: list[str], subject: str, text: str, name: str = "") -> emails.Message:
        return emails.Message(
            id=f"demo{number}", thread_id=f"demo{number}", date=ago(days), sender=sender, sender_name=name, to=to,
            subject=subject, text=text, url="https://mail.google.com/mail/#inbox",
        )

    emails.store(db, [
        email(1, 26, "daniel@cholabs.example", [ME], "Claim volume", "Hi,\n\nAbout 4,000 claims a month, a third of them molecular.\n\nDaniel", "Daniel Cho"),
        email(2, 25, ME, ["daniel@cholabs.example"], "Re: Claim volume", "Hi Daniel,\n\nThank you. I will send a price for your two largest payers.\n\nOn Mon, Daniel Cho <daniel@cholabs.example> wrote:\n> About 4,000 claims a month"),
        email(3, 1, "daniel@cholabs.example", [ME], "Re: Claim volume", "Any news on the pricing?", "Daniel Cho"),
        email(4, 9, ME, ["priya@nairpath.example"], "Denials at Nair Pathology", "Hi Priya,\n\nHere is the summary we talked about."),
        email(5, 8, "zoe@nairpath.example", [ME, "priya@nairpath.example"], "Re: Denials at Nair Pathology", "I run billing for Priya. Can you send the BAA to me?", "Zoe Marsh"),
        email(6, 7, "priya@nairpath.example", [ME, "zoe@nairpath.example"], "Re: Denials at Nair Pathology", "Zoe has it from here. Thanks!", "Priya Nair"),
        email(7, 5, "robert@kleinbilling.example", [ME], "After the demo", "Good demo. Send the BAA and we start with one client.", "Robert Klein"),
    ], mailbox=ME, finished=["daniel-cho-demo", "robert-klein-demo", priya], through=ago(0.1), now=now)
    for doc_id, channel, days, note in (
        ("daniel-cho-demo", "call", 24, "Asked about bundling denials. Wants a price for two payers first."),
        ("robert-klein-demo", "meeting", 6, "Showed the demo to Robert and the billing lead."),
    ):
        contacts.log_communication(db, doc_id, channel, ago(days).date(), note, created_by="demo", tz=TZ, now=now)


    # What the reply check said; Daniel's newest email is not checked yet.
    for doc_id, verdict, waiting_for in (
        ("maya-torres-demo", "needed", "What you do about bundling denials"),
        ("robert-klein-demo", "needed", "The BAA, to start with one client"),
    ):
        newest = pipeline.load_transcripts(db, [doc_id])[doc_id]["newest_inbound_id"]
        db.collection("analysis").document(doc_id).set(
            {"reply_verdict": verdict, "reply_waiting_for": waiting_for, "reply_message_id": newest}, merge=True)


async def _no_outreach_service(url, api_key, name, arguments) -> dict:
    return {"ok": False, "reason": "demo", "detail": "In the demo no process step runs."}


async def _no_gemini(**_kwargs):
    return SimpleNamespace(
        text="Hi, this text stands in for the message Gemini writes: the demo does not call it.",
        model_version="the demo", usage_metadata=None, candidates=None,
    )


def app():
    """The webapp over the made-up people. Every way out is replaced first."""
    db = FakeFirestore()
    people = ("maya-torres-demo", "daniel-cho-demo", "robert-klein-demo", "sam-field-demo", "lena-ortiz-demo")
    linkedin = FakeUnipile(chats=[chat(f"chat-{doc_id}", provider_id_of(doc_id)) for doc_id in people])
    clients.firestore_client = lambda: db
    clients.unipile_client = lambda: linkedin
    clients.storage_client = FakeStorage
    clients.gemini_client = None
    routine.call_tool = _no_outreach_service
    compose.gemini = lambda: SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_no_gemini)))
    _fill(db, datetime.now(UTC))
    return webapp_app.create_app(
        WebappSettings(allowed_email=ME, outreach_url="https://demo.invalid/mcp/", dev_user=ME, iap_audience=None, _env_file=None),
        outreach=OutreachSettings(api_key="demo-key-not-a-real-secret", tz=TZ, _env_file=None),
        contacts=projection.Contacts(lambda: db),
    )
