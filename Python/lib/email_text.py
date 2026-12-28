"""The new part of an email's plain text. Pure: no mail account, no network.

A reply carries the earlier messages under it. Left in, your own words would
stand in the person's email, on their page and in what Gemini reads. When
the rules are not sure, the text is kept whole."""

import re

#: Stands in for an email with nothing to read, such as a picture alone.
NO_TEXT = "(no readable text)"

#: "On Mon, Dec 8, 2026 at 9:14 AM Ann <a@x.com> wrote:", which a mail program
#: may break over some lines. A second line that starts with "On" starts over.
_ON_WROTE = re.compile(r"^On\b(?:(?!\n[ \t]*\n|\nOn\b)[\s\S]){0,300}?\bwrote:[ \t]*$", re.M)

#: What tells such a line from a sentence: a year, a time or an address.
_FROM_A_PROGRAM = re.compile(r"\d{4}|\d:\d\d|[<@]")

#: Outlook's block: a "From:" line, then header lines, one of them the date it
#: was sent. "From: 01/02/2026", "To: 01/31/2026" are dates of service.
_OUTLOOK = re.compile(r"^\*{0,2}From:.*\n(?:\*{0,2}(?:To|Cc|Bcc|Reply-To|Subject):.*\n)*\*{0,2}(?:Sent|Date):", re.M)
_ORIGINAL = re.compile(r"^-{2,}[ \t]*Original Message[ \t]*-{2,}", re.M | re.I)
_FORWARDED = re.compile(r"^-{2,}[ \t]*Forwarded message[ \t]*-{2,}", re.M | re.I)
_FORWARD_SUBJECT = re.compile(r"\s*(?:fw|fwd)\s*:", re.I)

#: The line Outlook draws above its block.
_RULE = re.compile(r"\n[_-]{5,}\s*$")

#: Mail programs break plain text between 72 and 78 characters.
_WRAPPED_FROM, _WRAPPED_TO = 72, 78
_LIST_ITEM = re.compile(r"\s*(?:[-*•>]|\d+[.)])\s")


def _without_reply(text: str) -> str:
    """`text` without what an "On ... wrote:" line introduces. When quoted
    lines are marked with `>`, only those go: an answer may stand between them."""
    for header in _ON_WROTE.finditer(text):
        after = text[header.end():].split("\n")
        if any(line.startswith(">") for line in after):
            return text[:header.start()] + "\n".join(line for line in after if not line.startswith(">"))
        if _FROM_A_PROGRAM.search(header[0]):
            return text[:header.start()]
    return text


def cut_quoted(text: str | None, subject: str = "") -> tuple[str, bool]:
    """The text without the earlier messages, and whether something was cut.
    A forwarded message stays whole, known by its `subject` or by the line
    above it, and so does a text that is all quote."""
    whole = (text or "").replace("\r\n", "\n").strip()
    if not whole:
        return NO_TEXT, False
    if _FORWARD_SUBJECT.match(subject):
        return whole, False
    # A forwarded message inside an earlier message goes with it.
    forwarded = _FORWARDED.search(whole)
    new = whole[:forwarded.start()].strip() if forwarded else whole
    kept = _without_reply(new)
    for mark in (_OUTLOOK, _ORIGINAL):
        if found := mark.search(kept):
            kept = _RULE.sub("", kept[:found.start()].rstrip())
    kept = kept.strip()
    return (kept, True) if kept and kept != new else (whole, False)


def unwrap(text: str) -> str:
    """`text` with the lines a mail program broke joined again. A line was
    broken when the next line's first word would not have fitted on it."""
    lines = text.split("\n")
    joined = lines[:1]
    for before, line in zip(lines, lines[1:]):
        word = line.split(" ", 1)[0]
        if (
            word and before.strip() and len(before) <= _WRAPPED_TO
            and len(before) + 1 + len(word) > _WRAPPED_FROM and not _LIST_ITEM.match(line)
        ):
            joined[-1] += " " + line
        else:
            joined.append(line)
    return "\n".join(joined)
