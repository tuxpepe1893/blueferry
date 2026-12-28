"""Bounded, transient message context for OTP eligibility; never persisted."""
from __future__ import annotations

import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from blueferry.ancs.constants import (
    ANCS_MESSAGE_CAPS_REQUESTED,
    ANCS_MESSAGE_MAX_BYTES,
    MESSAGES_APP_ID,
)
from blueferry.ancs.events import AncsEvent
from blueferry.events import (
    SmsEvent,
    canonical_address,
    parse_map_timestamp,
    spelled_on_keypad,
)
from blueferry.grouping import (
    CORRELATION_WINDOW_SECONDS,
    correlate_group_events,
    group_members_from_ancs,
    named_group_from_ancs,
)
from blueferry.otp import MAX_OTP_MESSAGE_CHARS

_MAX_CONTEXT_RECORDS = 128
# A code this old has probably expired or been used; copying it would
# surprise the user by replacing whatever they copied since.
MAX_CODE_AGE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class OtpMetadata:
    timestamp: datetime | None
    is_read: bool


class OtpContext:
    """Use actual MAP and Messages ANCS arrivals to recognize group messages.

    Retain enough non-candidate messages to preserve ambiguous correlation.
    No archive or phone access is needed, including with storage disabled.
    """

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self._records: OrderedDict[tuple[str, str], tuple[datetime, dict]] = OrderedDict()

    def _remember(self, key: tuple[str, str], payload: dict) -> None:
        self._prune()
        payload["body"] = str(payload.get("body") or "")[:MAX_OTP_MESSAGE_CHARS + 1]
        self._records[key] = (self._now(), payload)
        self._records.move_to_end(key)
        while len(self._records) > _MAX_CONTEXT_RECORDS:
            self._records.popitem(last=False)

    def _prune(self) -> None:
        # Retain records for 2x the correlation window so an ANCS record that
        # arrived before a MAP message stays available throughout the full
        # correlation window of that message. Per-pair matching in
        # _ancs_matches() and correlate_group_events() still enforces
        # CORRELATION_WINDOW_SECONDS.
        cutoff = self._now() - timedelta(seconds=2 * CORRELATION_WINDOW_SECONDS)
        for key, (arrived, _record) in list(self._records.items()):
            if arrived < cutoff:
                del self._records[key]

    def message(self, event: SmsEvent) -> None:
        if getattr(event, "kind", None) != "sms_received":
            return
        to_dict = getattr(event, "to_dict", None)
        if not callable(to_dict):
            return
        key_id = getattr(event, "message_path", None) or getattr(event, "handle", None)
        if not key_id:
            return
        key = ("sms", str(key_id))
        payload = to_dict()
        previous = self._records.get(key)
        if previous and previous[1].get("is_read"):
            payload["is_read"] = True
        self._remember(key, payload)

    def ancs(self, event: AncsEvent) -> None:
        if getattr(event, "app_id", None) != MESSAGES_APP_ID:
            return
        correlation_dict = getattr(event, "correlation_dict", None)
        if not callable(correlation_dict):
            return
        self._remember(("ancs", str(event.notification_id)), correlation_dict())

    def read(self, handle: str) -> None:
        for _arrived, record in self._records.values():
            if record.get("kind") == "sms_received" and record.get("handle") == handle:
                record["is_read"] = True

    def is_read(self, event: SmsEvent) -> bool:
        stored = self._records.get(("sms", event.message_path or event.handle))
        return event.is_read or bool(stored and stored[1].get("is_read"))

    def is_group(self, event: SmsEvent) -> bool:
        if (
            event.group_key
            or getattr(event, "group_name", None)
            or getattr(event, "group_members", None)
        ):
            return True
        self._prune()
        records = [record for _arrived, record in self._records.values()]
        for record in correlate_group_events(records):
            if record.get("handle") == event.handle and record.get("group_key"):
                return True
        # An ambiguous join cannot certify which repeated MAP message was in
        # the group. Suppress all plausible matches rather than copying one.
        for record in records:
            if not (group_members_from_ancs(record) or named_group_from_ancs(record)):
                continue
            if _ancs_matches(record, event.body, event.seen_at):
                return True
        return False

    def direct_notification(self, event: SmsEvent) -> dict | None:
        """Return the one Messages ANCS record proving a 1:1 message, or None.

        Exactly one Messages notification must match this message and no other
        retained message, carry a non-empty title with no subtitle, agree on
        any canonical sender address or resolved contact name, have a fresh
        iPhone date if present, and nothing may mark it as a group. Anything
        less is not evidence.
        """
        if not event.handle or self.is_group(event):
            return None
        records = [record for _arrived, record in self._records.values()]
        direct_caps = (ANCS_MESSAGE_MAX_BYTES,)
        notifications = [
            record for record in records
            if record.get("kind") == "ancs_notification"
            and _ancs_matches(record, event.body, event.seen_at, caps=direct_caps)
        ]
        if len(notifications) != 1:
            return None
        notification = notifications[0]
        title = _clean_title(notification.get("title"))
        subtitle = str(notification.get("subtitle") or "").strip()
        if not title or subtitle:
            return None
        if group_members_from_ancs(notification) or named_group_from_ancs(notification):
            return None
        title_address = canonical_address(title)
        sender_address = canonical_address(event.sender_address)
        if (
            title_address is not None
            and sender_address is not None
            and title_address != sender_address
        ):
            return None
        trusted_name = _clean_title(event.contact_name)
        if (
            title_address is None
            and trusted_name
            and title.casefold() != trusted_name.casefold()
        ):
            return None
        if not _notification_date_is_fresh(notification, event, self._now()):
            return None
        messages = [
            record for record in records
            if record.get("kind") == "sms_received"
            and _ancs_matches(
                notification, record.get("body"), record.get("seen_at"), caps=direct_caps,
            )
        ]
        if len(messages) != 1 or messages[0].get("handle") != event.handle:
            return None
        return notification

    def is_direct(self, event: SmsEvent) -> bool:
        """True only when Messages ANCS has already shown a one-to-one message."""
        return self.direct_notification(event) is not None

    def is_direct_person(self, event: SmsEvent) -> bool:
        """True only for an unambiguous 1:1 non-alphanumeric direct message."""
        if getattr(event, "sender_alphanumeric", None):
            return False
        notification = self.direct_notification(event)
        if notification is None:
            return False
        title = _clean_title(notification.get("title"))
        return not spelled_on_keypad(title, str(event.sender_address or ""))

    def clear(self) -> None:
        self._records.clear()


def _clean_title(value: object) -> str:
    # iOS wraps phone numbers in invisible Unicode format characters (Cf).
    return "".join(
        char for char in str(value or "") if unicodedata.category(char) != "Cf"
    ).strip()


def _notification_date_is_fresh(
    record: dict, event: SmsEvent, now: datetime,
) -> bool:
    """When ANCS carries the iPhone's post time, require it to be fresh.

    Unflagged reconnect replays arrive with a current ``seen_at`` but keep
    the original ``date``. Without a ``date`` attribute the check is neutral;
    a present but unparseable or stale ``date`` fails closed.
    """
    raw_date = str(record.get("date") or "").strip()
    if not raw_date:
        return True
    posted = parse_map_timestamp(raw_date)
    if posted is None:
        return False
    try:
        if now - posted > MAX_CODE_AGE:
            return False
        if abs((posted - event.seen_at).total_seconds()) > CORRELATION_WINDOW_SECONDS:
            return False
        if (
            event.timestamp is not None
            and abs((posted - event.timestamp).total_seconds()) > CORRELATION_WINDOW_SECONDS
        ):
            return False
    except TypeError:
        return False
    return True


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value or ""))
    except (ValueError, TypeError):
        return None


def _ancs_matches(
    record: dict,
    message_body: object,
    message_seen_at: object,
    *,
    caps: tuple[int, ...] = ANCS_MESSAGE_CAPS_REQUESTED,
) -> bool:
    """Whether a Messages ANCS record may be the notification for a MAP body."""
    body = str(record.get("body") or "")
    when = _parse_time(record.get("seen_at"))
    seen_at = _parse_time(message_seen_at)
    if not body or when is None or seen_at is None:
        return False
    try:
        age = abs((when - seen_at).total_seconds())
    except TypeError:
        return False
    if age > CORRELATION_WINDOW_SECONDS:
        return False
    message = str(message_body or "")
    if body == message:
        return True
    encoded = body.rstrip("\ufffd").encode("utf-8")
    if any(cap - 3 <= len(encoded) <= cap for cap in caps):
        return message.encode("utf-8").startswith(encoded)
    return False
