"""A manual Qt reply to one displayed address, never proof of a direct chat."""
from __future__ import annotations

import json
from collections.abc import Sequence

from blueferry.events import normalize_phone
from blueferry.recipients import (
    SENDER_REPLY_TOKEN_PREFIX,
    InvalidRecipient,
    sender_reply_token,
    validate_recipient,
)

# Older daemons recognize a sender confirmation but cannot match this version.
REVIEW_PREFIX = SENDER_REPLY_TOKEN_PREFIX + "review:"


def reviewed_sender(
    threads: Sequence[dict], key: str, *, handle: str | None = None, session: str | None = None,
) -> tuple[str, str] | None:
    """Bind a sender-only choice to this session and exact visible message.

    The client supplies the clicked handle for the first prompt. Both sides
    recompute the binding from the newest message before accepting the choice.
    The daemon supplies its own current session, including at dequeue.
    """
    matches = [
        thread for thread in threads if thread["key"] == key or key in thread.get("aliases", ())
    ]
    if not key or len(matches) != 1 or matches[0]["key"] != key:
        return None
    thread = matches[0]
    recipients = thread.get("recipients") or []
    messages = thread.get("messages") or []
    if session is None:
        session = thread.get("reply_session")
    if (
        not session or thread.get("is_group") is not False
        or thread.get("group_ambiguous") is not False
        or thread.get("reply_ready") is not True or thread.get("sender_reply_token")
        or thread.get("participants_required") or thread.get("messages_truncated")
        or len(recipients) != 1 or not messages
    ):
        return None
    message = messages[-1]
    anchor = message.get("handle")
    if (
        not isinstance(anchor, str) or not anchor.strip()
        or not message.get("timestamp") or message.get("outgoing") is not False
        or message.get("address") != recipients[0] or not isinstance(recipients[0], str)
        or (handle is not None and handle != anchor)
        or sum(
            item.get("handle") == anchor
            for row in threads for item in row.get("messages", ())
        ) != 1
    ):
        return None
    try:
        address = validate_recipient(recipients[0])
    except InvalidRecipient:
        return None
    if "@" not in address and not normalize_phone(address):
        return None
    route = json.dumps([session, key, address], separators=(",", ":"))
    binding = sender_reply_token(route, [message]).removeprefix(SENDER_REPLY_TOKEN_PREFIX)
    return address, REVIEW_PREFIX + binding
