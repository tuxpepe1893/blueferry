"""Inline quick-reply on 1:1 incoming message popups (KDE Plasma inline-reply)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import blueferry.backend_operations as backend_ops_mod
import blueferry.sinks.libnotify as libnotify_mod
from blueferry import config
from blueferry.ancs.constants import MESSAGES_APP_ID, CategoryID
from blueferry.ancs.events import AncsEvent
from blueferry.backend_operations import BackendDependencies, BackendOperations
from blueferry.daemon import Daemon
from blueferry.errors import SendOutcomeUnknownError
from blueferry.event_dispatcher import EventDispatcher
from blueferry.events import SmsEvent
from blueferry.history import append_event
from blueferry.limits import MAX_DESKTOP_MESSAGE_TRACKERS
from blueferry.otp_context import OtpContext
from blueferry.settings_store import SettingsStore
from blueferry.sinks.libnotify import LibnotifySink, _MessageReplyTarget
from blueferry.storage_security import NO_STORAGE, PLAINTEXT_STORAGE, StorageSecurity

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)


class _FakeBus:
    def list_names(self) -> list[str]:
        return []

    def add_signal_receiver(self, *_args, **_kwargs):
        class _Sub:
            def remove(self) -> None:
                return None

        return _Sub()


class _FakeNotif:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []
        self.closed: list[int] = []
        self._next_id = 100

    def Notify(self, *args, **kwargs):
        self.calls.append(args)
        self.kwargs.append(kwargs)
        self._next_id += 1
        if "reply_handler" in kwargs and callable(kwargs["reply_handler"]):
            kwargs["reply_handler"](self._next_id)
        return self._next_id

    def CloseNotification(self, nid, **_kwargs):
        self.closed.append(int(nid))
        return None


def _sink(
    monkeypatch,
    *,
    inline: bool = True,
    policy: str = "messages",
    replies: list[tuple] | None = None,
    now=lambda: NOW,
    inline_reply_enabled=None,
    message_context: OtpContext | None = None,
) -> tuple[LibnotifySink, list[tuple]]:
    monkeypatch.setattr(libnotify_mod, "get_session_bus", lambda: _FakeBus())
    recorded = replies if replies is not None else []
    sink = LibnotifySink.__new__(LibnotifySink)
    sink._notif = _FakeNotif()
    sink._pending = {}
    sink._msg_subs = {}
    sink._open_messages = {}
    sink._message_popups = {}
    sink._message_reply_targets = {}
    sink._call_notifications = {}
    sink._call_popups = {}
    sink._call_shown = {}
    sink._call_starts = {}
    sink._call_reply_texts = {}
    sink._activation_tokens = {}
    sink._open_apps = {}
    sink._click_ids = {}
    sink._dismissed_clicks = {}
    sink._ancs_actions = {}
    sink._ancs_retries = {}
    sink._ancs_popups = {}
    sink._plugin_popups = {}
    sink._notification_policy = lambda: policy
    sink._contacts_only_notifications = None
    sink._contact_photo = None
    sink._on_open_message = None
    sink._on_message_reply = lambda *args: recorded.append(args)
    sink._inline_reply_enabled = inline_reply_enabled
    sink._now = now
    sink._owns_message_context = message_context is None
    sink._message_context = (
        message_context if message_context is not None else OtpContext(now)
    )
    sink._on_call_action = None
    sink._defer_mark_read = lambda _path: None
    sink._server_actions = True
    sink._server_inline_reply = inline
    return sink, recorded


def _sms(**overrides) -> SmsEvent:
    fields = dict(
        kind="sms_received",
        handle="message1",
        sender_address="+15551234567",
        sender_phone_norm="15551234567",
        contact_name="Alice",
        body="Hey there",
        timestamp=NOW,
        is_read=False,
        message_path="/org/bluez/obex/client/session0/message1",
        seen_at=NOW,
    )
    fields.update(overrides)
    return SmsEvent(**fields)


def _ancs(**overrides) -> AncsEvent:
    fields = dict(
        notification_id=50,
        category=CategoryID.Social,
        app_id=MESSAGES_APP_ID,
        app_name="Messages",
        title="Alice",
        subtitle="",
        body="Hey there",
        date=NOW.strftime("%Y%m%dT%H%M%SZ"),
        seen_at=NOW,
    )
    fields.update(overrides)
    return AncsEvent(**fields)


def test_direct_phone_message_with_ancs_offers_inline_reply_and_sends_text(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True, policy="messages")

    # Messages ANCS must update correlation even under the default "messages" policy.
    sink.handle_ancs(_ancs())
    assert sink._notif.calls == []
    sink.handle(_sms())

    notify = sink._notif.calls[0]
    assert list(notify[5]) == ["default", "Open conversation", "inline-reply", "Reply…"]
    assert notify[6]["x-kde-reply-placeholder-text"] == "Reply to Alice"

    sink._on_replied(101, "  On my way!  ")
    # One-shot per popup, blank and unknown ids ignored.
    sink._on_replied(101, "Duplicate")
    sink._on_replied(999, "Unknown")

    assert recorded == [
        ("message1", "+15551234567", "On my way!", "/org/bluez/obex/client/session0/message1"),
    ]


def test_direct_apple_id_email_message_with_ancs_offers_inline_reply(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    sink.handle_ancs(_ancs(title="alice@icloud.com"))
    sink.handle(_sms(sender_address="alice@icloud.com", sender_phone_norm=None))
    sink._on_replied(101, "Sounds good")

    assert recorded == [
        ("message1", "alice@icloud.com", "Sounds good", "/org/bluez/obex/client/session0/message1"),
    ]


def test_live_map_without_ancs_fails_closed_to_open_conversation(monkeypatch) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    # Live MAP SmsEvent has no group_* fields; without ANCS proving 1:1, fail closed.
    sink.handle(_sms())

    notify = sink._notif.calls[0]
    assert list(notify[5]) == ["default", "Open conversation"]
    assert "x-kde-reply-placeholder-text" not in notify[6]
    sink._on_replied(101, "Should not send")
    assert recorded == []


@pytest.mark.parametrize(
    "ancs_overrides",
    [
        {"title": "Alice", "subtitle": "Family"},
        {"title": "Alice", "subtitle": "To you & Bob"},
        {"title": "Alice", "subtitle": "Pour vous et Bob"},
        {"title": "Bob", "subtitle": ""},
        {"title": "+15559990000", "subtitle": ""},
        {"title": "Alice", "subtitle": "", "date": (NOW - timedelta(minutes=10)).strftime("%Y%m%dT%H%M%SZ")},
    ],
)
def test_live_map_group_or_mismatched_ancs_fails_closed(
    monkeypatch, ancs_overrides,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True, policy="messages")

    sink.handle_ancs(_ancs(**ancs_overrides))
    sink.handle(_sms())

    notify = sink._notif.calls[0]
    assert list(notify[5]) == ["default", "Open conversation"]
    sink._on_replied(101, "Should not send")
    assert recorded == []


def test_ambiguous_ancs_and_alphanumeric_keypad_match_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)

    # Two matching Messages notifications (direct + group) -> ambiguous -> fail closed.
    ambig_sink, _ = _sink(monkeypatch, inline=True)
    ambig_sink.handle_ancs(_ancs(notification_id=50, title="Alice", subtitle=""))
    ambig_sink.handle_ancs(_ancs(notification_id=51, title="Alice", subtitle="Family"))
    ambig_sink.handle(_sms())
    assert list(ambig_sink._notif.calls[0][5]) == ["default", "Open conversation"]

    # ANCS title spelling the numeric sender on a phone keypad -> alphanumeric sender.
    keypad_sink, _ = _sink(monkeypatch, inline=True)
    keypad_sink.handle_ancs(_ancs(notification_id=52, title="BANKOTP", subtitle=""))
    keypad_sink.handle(_sms(sender_address="2265687", sender_phone_norm="2265687", contact_name=None))
    assert list(keypad_sink._notif.calls[0][5]) == ["default", "Open conversation"]


def test_late_ancs_group_arrival_before_submit_revokes_inline_reply(monkeypatch) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    # Direct ANCS + MAP arrive -> inline reply initially offered.
    sink.handle_ancs(_ancs(notification_id=50, title="Alice", subtitle="", body="ok"))
    sink.handle(_sms(body="ok"))
    assert "inline-reply" in list(sink._notif.calls[0][5])
    assert 101 in sink._message_reply_targets

    # Late group ANCS with the same body arrives before the user submits.
    sink.handle_ancs(_ancs(notification_id=51, title="Alice", subtitle="To you & Bob", body="ok"))

    assert 101 not in sink._message_reply_targets
    # Open popup was asynchronously replaced without inline-reply.
    update_args = sink._notif.calls[-1]
    update_kwargs = sink._notif.kwargs[-1]
    assert int(update_args[1]) == 101
    assert list(update_args[5]) == ["default", "Open conversation"]
    assert "x-kde-reply-placeholder-text" not in update_args[6]
    assert callable(update_kwargs["reply_handler"])
    assert callable(update_kwargs["error_handler"])

    sink._on_replied(101, "Late reply")
    assert recorded == []


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("+1 (555) 123-4567", "+15551234567"),
        ("555-123-4567", "5551234567"),
        ("alice@icloud.com", "alice@icloud.com"),
        ("(555) 123-4567", None),
        ("+", None),
        ("12", None),
        ("12345", None),
        ("223956", None),
        ("a..b@icloud.com", None),
        (".alice@icloud.com", None),
        ("alice@.icloud.com", None),
        ("Mom", None),
    ],
)
def test_recipient_validation_uses_validate_recipient_and_excludes_shortcodes(
    monkeypatch, address, expected,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    sink.handle_ancs(_ancs(title="Alice"))
    sink.handle(_sms(sender_address=address, sender_phone_norm=None))

    actions = list(sink._notif.calls[0][5])
    if expected is None:
        assert "inline-reply" not in actions
    else:
        assert "inline-reply" in actions
        sink._on_replied(101, "Hello")
        assert recorded == [
            ("message1", expected, "Hello", "/org/bluez/obex/client/session0/message1"),
        ]


def test_inline_reply_skipped_for_groups_shortcodes_hidden_content_non_inline_and_disabled(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)

    for overrides in (
        {"group_key": "named:Family", "group_name": "Family"},
        {"group_members": ["Alice", "Bob"]},
        {"sender_alphanumeric": "BANKOTP"},
    ):
        sink, _ = _sink(monkeypatch, inline=True)
        sink.handle_ancs(_ancs())
        sink.handle(_sms(**overrides))
        assert "inline-reply" not in list(sink._notif.calls[0][5])

    non_inline_sink, _ = _sink(monkeypatch, inline=False)
    non_inline_sink.handle_ancs(_ancs())
    non_inline_sink.handle(_sms())
    assert "inline-reply" not in list(non_inline_sink._notif.calls[0][5])

    disabled_sink, _ = _sink(monkeypatch, inline=True, inline_reply_enabled=lambda: False)
    disabled_sink.handle_ancs(_ancs())
    disabled_sink.handle(_sms())
    assert "inline-reply" not in list(disabled_sink._notif.calls[0][5])

    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", False)
    private_sink, _ = _sink(monkeypatch, inline=True)
    private_sink.handle_ancs(_ancs())
    private_sink.handle(_sms())
    assert "inline-reply" not in list(private_sink._notif.calls[0][5])


def test_closed_popup_and_sink_close_drop_inline_reply_state(monkeypatch) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    sink.handle_ancs(_ancs())
    sink.handle(_sms())
    sink._on_closed(101, 1)
    sink._on_replied(101, "Too late")
    assert recorded == []

    # close() clears targets and owned correlation context.
    sink.handle_ancs(_ancs(notification_id=55, body="Second"))
    sink.handle(_sms(handle="message2", body="Second"))
    assert 102 in sink._message_reply_targets
    sink.close()
    assert sink._message_reply_targets == {}
    assert sink._message_context._records == {}


def test_overlong_reply_preserves_target_and_failure_notices_are_async(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    sink, recorded = _sink(monkeypatch, inline=True)

    sink.handle_ancs(_ancs())
    sink.handle(_sms())
    sink._on_replied(101, "x" * 1001)

    assert recorded == []
    notice = sink._notif.calls[-1]
    notice_kwargs = sink._notif.kwargs[-1]
    assert "1000" in notice[4]
    assert "+15551234567" not in notice[4]
    assert callable(notice_kwargs["reply_handler"])
    assert callable(notice_kwargs["error_handler"])

    # Target was not popped on overlong rejection, so a shortened retry succeeds.
    assert 101 in sink._message_reply_targets
    sink._on_replied(101, "Short enough now")
    assert recorded == [
        ("message1", "+15551234567", "Short enough now", "/org/bluez/obex/client/session0/message1"),
    ]

    sink.handle_message_reply_failed(unknown_outcome=True)
    assert "Check Messages" in sink._notif.calls[-1][4]
    assert callable(sink._notif.kwargs[-1]["reply_handler"])
    assert callable(sink._notif.kwargs[-1]["error_handler"])

    sink.handle_message_reply_failed(needs_review=True)
    assert "Open the conversation" in sink._notif.calls[-1][4]

    quiet, _ = _sink(monkeypatch, inline=True, policy="none")
    quiet.handle_message_reply_failed()
    assert quiet._notif.calls == []


def test_prune_trackers_evicts_handleless_message_reply_targets(monkeypatch) -> None:
    sink, _ = _sink(monkeypatch, inline=True)
    for nid in range(1, MAX_DESKTOP_MESSAGE_TRACKERS + 5):
        sink._message_reply_targets[nid] = _MessageReplyTarget(
            f"m{nid}", "+15551234567", None, _sms(handle=f"m{nid}", message_path=None),
        )
        sink._prune_trackers()

    assert len(sink._message_reply_targets) == MAX_DESKTOP_MESSAGE_TRACKERS
    assert min(sink._message_reply_targets) == 5
    assert sink._notif.closed == [1, 2, 3, 4]


def test_event_dispatcher_wires_inline_reply_and_latches_late_group_block() -> None:
    captured: dict[str, object] = {}
    failed_calls: list[tuple[bool, bool]] = []

    class _FakeSink:
        name = "libnotify"

        def handle_message_reply_failed(
            self, *, unknown_outcome: bool = False, needs_review: bool = False,
        ) -> None:
            failed_calls.append((unknown_outcome, needs_review))

        def handle(self, _event) -> None:
            return None

        def handle_ancs(self, _event) -> None:
            return None

    def _factory(**kwargs):
        captured.update(kwargs)
        return _FakeSink()

    def _reply_cb(handle: str, recipient: str, text: str, path: str | None) -> None:
        return None

    def _enabled() -> bool:
        return True

    clock = [NOW]
    dispatcher = EventDispatcher(
        contacts=object(),
        defer_mark_read=lambda _p: None,
        on_message_reply=_reply_cb,
        inline_reply_enabled=_enabled,
        notification_sink_factory=_factory,
        now=lambda: clock[0],
    )
    dispatcher._setup_complete = True
    assert dispatcher._ensure_libnotify_sink() is True
    assert captured["on_message_reply"] is _reply_cb
    assert captured["inline_reply_enabled"] is _enabled
    assert isinstance(captured["message_context"], OtpContext)

    # Direct ANCS + SMS -> not blocked; late group ANCS -> latched blocked.
    dispatcher.ancs(_ancs(notification_id=60, body="Meet at 6"))
    dispatcher.message(_sms(handle="h-direct", body="Meet at 6"), persist=False)
    assert dispatcher.message_reply_blocked("h-direct") is False

    # Live MAP without ANCS stays blocked even after the correlation window expires.
    dispatcher.message(_sms(handle="h-no-ancs", body="No ANCS yet"), persist=False)
    assert dispatcher.message_reply_blocked("h-no-ancs") is True

    dispatcher.ancs(_ancs(notification_id=61, subtitle="Family", body="Meet at 6"))
    assert dispatcher.message_reply_blocked("h-direct") is True

    clock[0] = NOW + timedelta(minutes=2)
    assert dispatcher.message_reply_blocked("h-no-ancs") is True
    assert dispatcher.message_reply_blocked("h-direct") is True

    dispatcher.message_reply_failed(unknown_outcome=True, needs_review=False)
    dispatcher.message_reply_failed(unknown_outcome=False, needs_review=True)
    assert failed_calls == [(True, False), (False, True)]

    dispatcher.stop()
    assert dispatcher._message_context._records == {}
    assert dispatcher._blocked_reply_handles == {}


def _daemon_with_operations(
    tmp_path,
    monkeypatch,
    *,
    policy: str = PLAINTEXT_STORAGE,
    send_impl=None,
    defer_obex: bool = False,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "EVENTS_DB", tmp_path / "events.db")
    settings = SettingsStore(tmp_path / "settings.json")
    settings.update(local_data=policy)
    storage = StorageSecurity(settings=settings, initialize=False)
    sent: list[tuple[str, str]] = []
    deferred_read: list[str] = []
    failed_notices: list[tuple[bool, bool]] = []
    queued_jobs: list[tuple] = []

    def _send_message(map_path, recipient, body):
        if send_impl is not None:
            return send_impl(map_path, recipient, body)
        sent.append((recipient, body))
        return "/org/bluez/obex/transfer1"

    monkeypatch.setattr(backend_ops_mod, "send_message", _send_message)

    def submit_obex(op, *, on_success, on_error):
        if defer_obex:
            queued_jobs.append((op, on_success, on_error))
            return
        try:
            result = op()
        except Exception as error:
            on_error(error)
        else:
            on_success(result)

    sessions = SimpleNamespace(
        map=SimpleNamespace(path="/org/bluez/obex/client/session0"),
        map_path="/org/bluez/obex/client/session0",
        report_error=lambda _err: None,
    )
    operations = BackendOperations(
        sessions,
        BackendDependencies(
            submit_obex=submit_obex,
            storage=storage,
        ),
    )

    def refresh_conversations(ready, failure):
        operations.prepare_conversations(
            lambda fn, *, on_success, on_error: on_success(fn()),
            ready,
            failure,
        )

    daemon = Daemon.__new__(Daemon)
    daemon.storage = storage
    daemon._dbus_service = SimpleNamespace(
        operations=operations,
        refresh_conversations=refresh_conversations,
    )
    daemon._defer_message_read_path = lambda path: deferred_read.append(path)
    daemon.events = EventDispatcher(
        contacts=object(),
        defer_mark_read=daemon._defer_message_read_path,
        now=lambda: NOW,
    )
    daemon.events.message_reply_failed = (
        lambda *, unknown_outcome=False, needs_review=False: failed_notices.append(
            (unknown_outcome, needs_review)
        )
    )
    return daemon, storage, sent, deferred_read, failed_notices, queued_jobs


def test_direct_ancs_survives_prune_within_correlation_window_and_late_group_blocks(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)

    # Direct ANCS at t=0, MAP at t=5; unrelated event + reply at t=62 (57s after MAP)
    # must NOT prematurely expire the t=0 direct ANCS record.
    clock = [NOW]
    sink, recorded = _sink(monkeypatch, inline=True, now=lambda: clock[0])
    sink.handle_ancs(_ancs(notification_id=62, body="Still direct?", seen_at=NOW))
    clock[0] = NOW + timedelta(seconds=5)
    t5 = clock[0]
    sink.handle(_sms(handle="h-t5", body="Still direct?", timestamp=t5, seen_at=t5))
    assert 101 in sink._message_reply_targets

    clock[0] = NOW + timedelta(seconds=62)
    t62 = clock[0]
    sink.handle_ancs(
        _ancs(
            notification_id=63,
            title="Bob",
            body="Unrelated ping",
            date=t62.strftime("%Y%m%dT%H%M%SZ"),
            seen_at=t62,
        )
    )
    assert 101 in sink._message_reply_targets
    sink._on_replied(101, "Yes, still direct")
    assert recorded == [
        ("h-t5", "+15551234567", "Yes, still direct", "/org/bluez/obex/client/session0/message1"),
    ]

    # Same setup, but a late group ANCS matching the t=5 message arrives at t=62
    # (57s after MAP -> inside CORRELATION_WINDOW_SECONDS) -> must revoke and block.
    clock2 = [NOW]
    sink2, recorded2 = _sink(monkeypatch, inline=True, now=lambda: clock2[0])
    sink2.handle_ancs(_ancs(notification_id=64, body="Meet soon", seen_at=NOW))
    clock2[0] = NOW + timedelta(seconds=5)
    sink2.handle(_sms(handle="h-t5-grp", body="Meet soon", timestamp=t5, seen_at=t5))
    assert 101 in sink2._message_reply_targets

    clock2[0] = NOW + timedelta(seconds=62)
    sink2.handle_ancs(
        _ancs(
            notification_id=65,
            subtitle="To you & Bob",
            body="Meet soon",
            date=t62.strftime("%Y%m%dT%H%M%SZ"),
            seen_at=t62,
        )
    )
    assert 101 not in sink2._message_reply_targets
    sink2._on_replied(101, "Should not send")
    assert recorded2 == []


def test_daemon_notification_message_reply_sends_verified_direct_thread(
    tmp_path, monkeypatch,
) -> None:
    daemon, storage, sent, deferred_read, failed_notices, _ = _daemon_with_operations(
        tmp_path, monkeypatch,
    )
    ancs = _ancs(body="Dinner?")
    sms = _sms(handle="h-ok", body="Dinner?")
    append_event(ancs.correlation_dict(), storage=storage)
    append_event(sms.to_dict(), storage=storage)
    daemon.events.ancs(ancs)
    daemon.events.message(sms, persist=False)

    daemon._notification_message_reply(
        "h-ok", "+15551234567", "Yes!", "/org/bluez/obex/client/session0/h-ok",
    )

    assert sent == [("+15551234567", "Yes!")]
    assert deferred_read == ["/org/bluez/obex/client/session0/h-ok"]
    assert failed_notices == []


def test_daemon_notification_message_reply_fails_closed_without_live_ancs_proof(
    tmp_path, monkeypatch,
) -> None:
    daemon, storage, sent, deferred_read, failed_notices, _ = _daemon_with_operations(
        tmp_path, monkeypatch,
    )
    # 1. History has a 1:1 message, but ANCS was missing/disconnected when live MAP arrived.
    sms_no_ancs = _sms(handle="h-no-ancs", body="Any news?")
    append_event(sms_no_ancs.to_dict(), storage=storage)
    daemon.events.message(sms_no_ancs, persist=False)
    daemon._notification_message_reply("h-no-ancs", "+15551234567", "Hi", "/p/no-ancs")

    # 2. History has a 1:1 message, but EventDispatcher never tracked or proved the handle.
    sms_untracked = _sms(handle="h-untracked", body="Old message")
    append_event(sms_untracked.to_dict(), storage=storage)
    daemon._notification_message_reply("h-untracked", "+15551234567", "Hi", "/p/untracked")

    assert sent == []
    assert deferred_read == []
    assert failed_notices == [(False, True), (False, True)]


def test_daemon_notification_message_reply_fails_closed_for_group_ambiguous_and_unready(
    tmp_path, monkeypatch,
) -> None:
    daemon, storage, sent, deferred_read, failed_notices, _ = _daemon_with_operations(
        tmp_path, monkeypatch,
    )

    # 1. Group message correlated via ANCS -> refused.
    group_ancs = _ancs(notification_id=70, subtitle="Family", body="Group ping")
    group_sms = _sms(handle="h-group", body="Group ping")
    append_event(group_ancs.correlation_dict(), storage=storage)
    append_event(group_sms.to_dict(), storage=storage)
    daemon.events.ancs(group_ancs)
    daemon.events.message(group_sms, persist=False)
    daemon._notification_message_reply("h-group", "+15551234567", "Hi", "/p/group")

    # 2. Ambiguous repeated body across direct + group -> refused.
    direct_ok = _ancs(notification_id=71, subtitle="", body="ok")
    group_ok = _ancs(notification_id=72, subtitle="To you & Bob", body="ok")
    ambig_sms = _sms(handle="h-ambig", body="ok")
    append_event(direct_ok.correlation_dict(), storage=storage)
    append_event(group_ok.correlation_dict(), storage=storage)
    append_event(ambig_sms.to_dict(), storage=storage)
    daemon.events.ancs(direct_ok)
    daemon.events.ancs(group_ok)
    daemon.events.message(ambig_sms, persist=False)
    daemon._notification_message_reply("h-ambig", "+15551234567", "Sure", "/p/ambig")

    # 3. Alphanumeric non-reply-ready thread -> refused.
    alpha_sms = _sms(
        handle="h-alpha",
        sender_address="2265687",
        sender_phone_norm="2265687",
        contact_name=None,
        sender_alphanumeric="BANKOTP",
        body="Your alert",
    )
    append_event(alpha_sms.to_dict(), storage=storage)
    daemon.events.message(alpha_sms, persist=False)
    daemon._notification_message_reply("h-alpha", "2265687", "STOP", "/p/alpha")

    # 4. Missing handle -> refused.
    daemon._notification_message_reply("h-missing", "+15551234567", "Hi", "/p/missing")

    assert sent == []
    assert deferred_read == []
    assert failed_notices == [(False, True)] * 4


def test_direct_reply_route_rejects_ambiguous_message_even_after_newer_1to1_message(
    tmp_path, monkeypatch,
) -> None:
    daemon, storage, sent, deferred_read, failed_notices, _ = _daemon_with_operations(
        tmp_path, monkeypatch,
    )
    # h-ambig arrives with conflicting direct + group ANCS (marked group_ambiguous).
    append_event(
        _ancs(notification_id=73, subtitle="", body="ok").correlation_dict(),
        storage=storage,
    )
    append_event(
        _ancs(notification_id=74, subtitle="To you & Bob", body="ok").correlation_dict(),
        storage=storage,
    )
    append_event(_sms(handle="h-ambig", body="ok").to_dict(), storage=storage)

    # A newer unambiguous 1:1 message arrives from the same sender, clearing the
    # thread-level group_ambiguous flag and making the thread reply_ready again.
    later = NOW + timedelta(minutes=5)
    append_event(
        _ancs(
            notification_id=75,
            subtitle="",
            body="Unrelated 1:1 follow-up",
            date=later.strftime("%Y%m%dT%H%M%SZ"),
            seen_at=later,
        ).correlation_dict(),
        storage=storage,
    )
    append_event(
        _sms(
            handle="h-newer",
            body="Unrelated 1:1 follow-up",
            timestamp=later,
            seen_at=later,
        ).to_dict(),
        storage=storage,
    )

    operations = daemon._dbus_service.operations
    threads = operations._conversations.threads()
    assert len(threads) == 1
    assert threads[0]["group_ambiguous"] is False
    assert threads[0]["reply_ready"] is True

    # Replying to h-ambig must STILL fail closed at send-time route resolution.
    errors: list[Exception] = []
    try:
        operations.send_direct_message_reply(
            "h-ambig",
            "+15551234567",
            "Replying to ambiguous message",
            lambda _t: None,
            errors.append,
        )
    except Exception as error:
        errors.append(error)

    assert len(errors) == 1
    assert sent == []
    assert deferred_read == []
    assert failed_notices == []


def test_daemon_notification_message_reply_rechecks_after_late_group_ancs_in_queue(
    tmp_path, monkeypatch,
) -> None:
    daemon, storage, sent, deferred_read, failed_notices, queued_jobs = (
        _daemon_with_operations(tmp_path, monkeypatch, defer_obex=True)
    )
    # Alice already has an older 1:1 direct message in history.
    append_event(
        _sms(
            handle="h-old-1to1",
            body="Earlier 1:1",
            timestamp=NOW - timedelta(hours=1),
            seen_at=NOW - timedelta(hours=1),
        ).to_dict(),
        storage=storage,
    )
    # New message arrives with direct ANCS; initially looks 1:1 when queued.
    direct_ancs = _ancs(notification_id=79, subtitle="", body="See you at 7")
    late_sms = _sms(handle="h-late-group", body="See you at 7")
    append_event(direct_ancs.correlation_dict(), storage=storage)
    append_event(late_sms.to_dict(), storage=storage)
    daemon.events.ancs(direct_ancs)
    daemon.events.message(late_sms, persist=False)

    daemon._notification_message_reply(
        "h-late-group", "+15551234567", "Sounds good", "/p/late",
    )
    assert len(queued_jobs) == 1

    # Before the OBEX turn runs, late group ANCS arrives and marks h-late-group
    # ambiguous/group (while Alice's older 1:1 thread still exists!).
    late_group_ancs = _ancs(notification_id=80, subtitle="To you & Bob", body="See you at 7")
    append_event(late_group_ancs.correlation_dict(), storage=storage)
    daemon.events.ancs(late_group_ancs)

    op, on_success, _on_error = queued_jobs.pop(0)
    on_success(op())

    assert sent == []
    assert deferred_read == []
    assert failed_notices == [(False, True)]


def test_daemon_notification_message_reply_fails_closed_without_storage_or_dbus_and_reports_unknown(
    tmp_path, monkeypatch,
) -> None:
    # Storage disabled -> no history -> fails closed even with direct live ANCS.
    daemon_no_store, _s, sent, _read, notices, _ = _daemon_with_operations(
        tmp_path / "nostore", monkeypatch, policy=NO_STORAGE,
    )
    ancs_no_store = _ancs(notification_id=81, body="No history")
    sms_no_store = _sms(handle="h1", body="No history")
    daemon_no_store.events.ancs(ancs_no_store)
    daemon_no_store.events.message(sms_no_store, persist=False)
    daemon_no_store._notification_message_reply("h1", "+15551234567", "Hi", "/p/1")
    assert sent == []
    assert notices == [(False, True)]

    # D-Bus service not up yet -> content-free failure notice.
    daemon_no_store._dbus_service = None
    daemon_no_store._notification_message_reply("h1", "+15551234567", "Hi", "/p/1")
    assert notices[-1] == (False, False)

    # Unknown send outcome -> unknown_outcome=True.
    def _unknown(_map, _rcpt, _body):
        raise SendOutcomeUnknownError()

    daemon_err, storage_err, _sent2, deferred_read, err_notices, _ = _daemon_with_operations(
        tmp_path / "err", monkeypatch, send_impl=_unknown,
    )
    err_ancs = _ancs(notification_id=82, body="Ping")
    err_sms = _sms(handle="h-err", body="Ping")
    append_event(err_ancs.correlation_dict(), storage=storage_err)
    append_event(err_sms.to_dict(), storage=storage_err)
    daemon_err.events.ancs(err_ancs)
    daemon_err.events.message(err_sms, persist=False)
    daemon_err._notification_message_reply("h-err", "+15551234567", "Pong", "/p/err")
    assert deferred_read == []
    assert err_notices == [(True, False)]
