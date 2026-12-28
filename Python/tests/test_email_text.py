"""`lib.email_text`: the new part of an email, without the earlier messages
under it. A person's page shows this text and Gemini reads it, so quoted text
left in would show your words as theirs."""

import pytest

from lib.email_text import NO_TEXT, cut_quoted, unwrap

OUTLOOK = "Yes.\n\nFrom: Vitali <v@x.com>\nSent: Monday\nTo: Ann\nSubject: Hi\n\nCan we talk?"
FORWARDED = "See below.\n---------- Forwarded message ---------\nFrom: Bob\nDate: Monday\nSubject: Hi\n\nHello"
SERVICE_DATES = "Dates of service\nFrom: 01/02/2026\nTo: 01/31/2026\nWe want a demo on Monday."
PAYER_WROTE = "Hi,\nOn 12/3 the payer wrote:\nclaim denied, no auth.\nCan you fix this?"
SENTENCES = "From: my side it is fine.\nOn Monday we wrote: nothing."


@pytest.mark.parametrize(("text", "kept", "cut"), [
    pytest.param("Sounds good.\n\nOn Mon, Dec 8, 2026 at 9:14 AM Vitali <v@x.com> wrote:\n> Can we talk?", "Sounds good.", True, id="gmail reply"),
    pytest.param("Yes.\n\nOn Mon, Dec 8, 2026 at 9:14 AM Vitali\n<v@x.com> wrote:\n> Can we talk?", "Yes.", True, id="header on two lines"),
    pytest.param("Yes.\n\nOn Mon, Dec 8, 2026 at 9:14 AM Vitali <v@x.com> wrote:\n\nCan we talk?", "Yes.", True, id="quoted text without marks"),
    pytest.param("On Monday I was out.\nOn Tue, Dec 9, 2026, Ann wrote:\n> Price?", "On Monday I was out.", True, id="a sentence that starts with On"),
    pytest.param(OUTLOOK, "Yes.", True, id="outlook reply"),
    pytest.param("Yes.\n\n________________________________\nFrom: Vitali\nDate: Monday\nTo: Ann\n\nCan we talk?", "Yes.", True, id="outlook reply with a line"),
    pytest.param("Yes.\n\n*From:* Vitali\n*Sent:* Monday\n*To:* Ann\n\nCan we talk?", "Yes.", True, id="outlook reply in bold"),
    pytest.param("Yes.\n-----Original Message-----\nCan we talk?", "Yes.", True, id="original message"),
    pytest.param("On Mon, Ann wrote:\n> Price?\nIt is 5%.\n> When?\nIn May.", "It is 5%.\nIn May.", True, id="answers between quoted lines"),
    pytest.param("> Can we talk?", "> Can we talk?", False, id="only quoted text"),
    pytest.param(OUTLOOK.removeprefix("Yes.\n\n"), OUTLOOK.removeprefix("Yes.\n\n"), False, id="only an outlook quote"),
    pytest.param(FORWARDED, FORWARDED, False, id="forwarded message"),
    pytest.param(SENTENCES, SENTENCES, False, id="the words in a sentence"),
    pytest.param("On Monday we wrote:\nnothing at all", "On Monday we wrote:\nnothing at all", False, id="a sentence that ends in wrote"),
    pytest.param("Yes.\r\n\r\nFrom: V\r\nSent: Monday\r\n\r\nHi", "Yes.", True, id="windows line ends"),
    pytest.param("Yes.\n\nFrom: V\nSubject: Hi\nDate: Monday\nTo: Ann\n\nHi", "Yes.", True, id="date after the subject"),
    pytest.param(SERVICE_DATES, SERVICE_DATES, False, id="dates of service"),
    pytest.param(PAYER_WROTE, PAYER_WROTE, False, id="what a payer wrote on a day"),
    pytest.param("Not interested.\n\nFrom: V\nSent: Monday\nTo: Ann\n\nA demo?\n\n" + FORWARDED, "Not interested.", True, id="forwarded message inside the quote"),
])
def test_the_earlier_messages_are_cut(text, kept, cut):
    assert cut_quoted(text) == (kept, cut)


@pytest.mark.parametrize(("subject", "cut"), [("FW: Vendor", False), (" fwd: Vendor", False), ("RE: FW: Vendor", True), ("Vendor", True)])
def test_a_forwarded_email_is_kept_whole(subject, cut):
    """Outlook forwards under the block it puts over a reply; the subject tells them apart."""
    assert cut_quoted(OUTLOOK, subject) == (("Yes.", True) if cut else (OUTLOOK, False))


@pytest.mark.parametrize("text", [None, "", "  \n "])
def test_an_email_without_text_says_so(text):
    assert cut_quoted(text) == (NO_TEXT, False)


def test_lines_a_mail_program_broke_are_joined_again():
    """Gmail breaks plain text at about 75 characters."""
    text = (
        "Hi Ann, my note probably slipped in a busy stretch of the last weeks; no\n"
        "worries if so. Here is the updated overview of what we have built since\n"
        "May.\n"
        "\n"
        "Best,\n"
        "Vitali"
    )
    assert unwrap(text) == (
        "Hi Ann, my note probably slipped in a busy stretch of the last weeks; no worries if so. "
        "Here is the updated overview of what we have built since May.\n\nBest,\nVitali"
    )


def test_lines_the_writer_broke_stay():
    text = "Two things:\n- the price for a laboratory with eighty thousand claims in one year\n- the start date\nAnn Lee, PhD\nPresident | Lee Pathology"
    assert unwrap(text) == text
