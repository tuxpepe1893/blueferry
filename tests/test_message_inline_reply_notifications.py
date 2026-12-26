"""A MAP sender alone cannot establish that a popup represents a direct chat."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from blueferry import config, event_dispatcher
from blueferry.ancs.constants import MESSAGES_APP_ID
from blueferry.ancs.events import AncsEvent
from blueferry.calls.model import CallEvent
from blueferry.obex.map_events import MapEventListener
from blueferry.sinks import libnotify
from blueferry.threads import build_threads
from tests.test_calls_notifications import _record
from tests.test_calls_quick_reply_notifications import _reply_sink


@pytest.fixture
def popups(monkeypatch):
    """Drive the production listener and dispatcher, with no bus or client."""
    opened = []
    messages = []
    sink, calls = _reply_sink(inline=True)
    sink._open_messages = {}
    sink._message_popups = {}
    sink._activation_tokens = {}
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", True)
    monkeypatch.setattr(libnotify, "get_session_bus", lambda: SimpleNamespace(
        list_names=lambda: [],
        add_signal_receiver=lambda *args, **kwargs: SimpleNamespace(remove=lambda: None),
    ))
    monkeypatch.setattr(libnotify, "select_client", lambda _names: None)
    monkeypatch.setattr(event_dispatcher, "request_message_activation",
                        lambda handle, token: opened.append((handle, token)))

    def factory(**options):
        sink._on_open_message = options["on_open_message"]
        return sink

    dispatcher = event_dispatcher.EventDispatcher(
        contacts=object(), defer_mark_read=lambda _path: None,
        notification_sink_factory=factory,
    )
    dispatcher._setup_complete = True
    assert dispatcher._ensure_libnotify_sink()

    def deliver(event):
        messages.append(event)
        dispatcher.message(event)

    listener = MapEventListener(
        SimpleNamespace(map=None), deliver, submit_obex=lambda *_args, **_kw: None,
        resolve_contact=lambda _address: "Contact",
    )
    listener._running = True

    def incoming(handle="message1", address="+12025550120"):
        path = f"/session/{handle}" if handle else None
        listener._fetched(handle, path, {}, SimpleNamespace(
            sender_address=address, sender_name=None, body="Same words", status="UNREAD",
        ))
        return messages[-1]

    return SimpleNamespace(sink=sink, incoming=incoming, opened=opened, calls=calls)


def notification(message, subtitle):
    return AncsEvent(
        notification_id=1, app_id=MESSAGES_APP_ID, app_name="Messages",
        title="Contact", subtitle=subtitle, body=message.body, seen_at=message.seen_at,
    ).correlation_dict()


@pytest.mark.parametrize("subtitle", ["Team", "To you & Other"])
def test_late_group_evidence_changes_an_apparently_direct_thread(popups, subtitle):
    event = popups.incoming()
    before, = build_threads([event.to_dict()])
    assert before["reply_ready"] and not before["is_group"]
    assert list(popups.sink._notif.calls[0][5]) == ["default", "Open conversation"]
    after, = build_threads([event.to_dict(), notification(event, subtitle)])
    assert after["is_group"]
    popups.sink._on_replied(41, "typed before the update")
    assert popups.calls == [] and popups.opened == []
    popups.sink._on_activation_token(41, "once")
    popups.sink._on_action(41, "default")
    assert popups.opened == [(event.handle, "once")]


def test_empty_subtitle_does_not_identify_a_direct_conversation(popups):
    event = popups.incoming()
    thread, = build_threads([event.to_dict(), notification(event, "")])
    assert thread["reply_ready"] and not thread["is_group"]
    assert "inline-reply" not in popups.sink._notif.calls[0][5]
    assert "x-kde-reply-placeholder-text" not in popups.sink._notif.calls[0][6]


def test_repeated_body_is_ambiguous_and_clicks_keep_the_original_handle(popups):
    events = [popups.incoming("message1"), popups.incoming("message2")]
    thread, = build_threads([*(e.to_dict() for e in events), notification(events[0], "Team")])
    assert thread["group_ambiguous"] and not thread["reply_ready"]
    for nid in (42, 41):
        popups.sink._on_replied(nid, "no automatic destination")
        popups.sink._on_action(nid, "default")
    assert popups.opened == [("message2", ""), ("message1", "")]
    assert not popups.calls


@pytest.mark.parametrize("address", ["+12025550120", "person@example.invalid", "+", "12", "123456", "(12", "a..b@example.invalid"])
def test_no_destination_is_inferred_from_the_sender(popups, address):
    popups.incoming(address=address)
    assert "inline-reply" not in popups.sink._notif.calls[0][5]
    popups.sink._on_replied(41, "no destination")
    assert popups.calls == [] and popups.opened == []


def test_untracked_events_cannot_accumulate_reply_actions(popups):
    for _ in range(12):
        popups.incoming(handle="")
    assert not popups.sink._open_messages and not popups.sink._pending
    assert all(not call[5] for call in popups.sink._notif.calls)


def test_popup_eviction_and_close_retire_clicks(popups, monkeypatch):
    monkeypatch.setattr(libnotify, "MAX_DESKTOP_MESSAGE_TRACKERS", 1)
    sink = popups.sink
    popups.incoming("first")
    sink._on_activation_token(41, "one")
    popups.incoming("second")
    assert 41 not in sink._activation_tokens
    assert set(sink._open_messages) == set(sink._pending) == {42}
    sink._on_replied(41, "obsolete")
    sink._on_action(41, "default")
    sink._on_closed(42, 1)
    sink._on_action(42, "default")
    popups.incoming("last")
    sink.close()
    sink._on_replied(43, "closed")
    sink._on_action(43, "default")
    assert not sink._open_messages and not sink._pending and not sink._msg_subs
    assert not popups.opened and not popups.calls


def test_private_content_and_ringing_call_keep_distinct_actions(popups, monkeypatch):
    monkeypatch.setattr(config, "SHOW_NOTIFICATION_CONTENT", False)
    event = popups.incoming()
    sink = popups.sink
    assert event.body not in sink._notif.calls[0][4]
    sink.handle_call(CallEvent("call_incoming", _record()))
    sink._on_replied(41, "message")
    assert popups.calls == []
    sink._on_replied(42, "x" * 1001)
    assert popups.calls == []
    sink._on_replied(42, "corrected")
    assert popups.calls == [("voicecall01", "decline-message", "corrected")]
