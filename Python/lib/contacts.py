"""Contact helpers shared by `linkedinmcp`, `webapp` and `lib.get_activity`."""

#: Industry labels the outreach targets (`OUTREACH_TARGET_INDUSTRIES` overrides it in the service).
TARGET_INDUSTRIES = ["RCM", "Pathology", "Medical Lab", "Physician Practice"]


#: The id of a person who is not on LinkedIn starts with this. No LinkedIn slug holds a dot.
EMAIL_ID_PREFIX = "email."


def on_linkedin(doc_id: str) -> bool:
    """Whether the contact is a LinkedIn profile; the only reader of the prefix."""
    return not doc_id.startswith(EMAIL_ID_PREFIX)


def profile_url(doc_id: str, stored: str | None) -> str | None:
    """The person's LinkedIn page, or `None` when they are not on LinkedIn."""
    if not on_linkedin(doc_id):
        return None
    return stored or f"https://www.linkedin.com/in/{doc_id}"


def headline(extracted: dict) -> str | None:
    """`occupation` (Unipile-fetched profiles), else `miniProfile.headline` (LinkedIn Helper)."""
    mini = extracted.get("miniProfile")
    return extracted.get("occupation") or (mini.get("headline") if isinstance(mini, dict) else None) or None


def activity_key(analysis: dict):
    """Sort key, newest first with `reverse=True`: the later of last reply and last sent; neither sorts last."""
    candidates = [d for d in (analysis.get("last_reply_date"), analysis.get("last_sent_date")) if d is not None]
    latest = max(candidates) if candidates else None
    return (latest is not None, latest)
