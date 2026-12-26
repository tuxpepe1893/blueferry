"""Only a deliberate sender selection can queue a Qt notification reply."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from blueferry import backend_operations
from blueferry.errors import ConfirmationRequiredError, NotFoundError
from blueferry.limits import MAX_OUTGOING_BODY_BYTES
from blueferry.models import Thread
from blueferry.notification_reply import REVIEW_PREFIX, reviewed_sender
from blueferry.threads import build_threads
from tests.test_backend_operations import _operations
from tests.test_message_inline_reply_notifications import notification, popups  # noqa: F401


def message(address="+12025550120"):
    return {
        "kind": "sms_received", "sender_address": address, "handle": "m1",
        "body": "Same words", "seen_at": "2026-10-01T12:00:00+00:00",
    }


@pytest.fixture
def route(monkeypatch):
    queue, sent = [], []
    operations = _operations(
        submit_obex=lambda work, **callbacks: queue.append((work, callbacks)),
    )
    rows = build_threads([message()])
    operations._conversations.threads = lambda: rows
    monkeypatch.setattr(
        backend_operations, "send_message",
        lambda _path, address, body: sent.append((address, body)) or "/mock/transfer",
    )

    def drain():
        while queue:
            work, callbacks = queue.pop(0)
            callbacks["on_success"](work())

    return SimpleNamespace(ops=operations, rows=rows, sent=sent, queue=queue, drain=drain)


@pytest.mark.parametrize("address", ["123", "123456", "+12", "+", "a..b@example.invalid", "Name"])
def test_no_shortcodes_or_unusable_addresses(route, address):
    thread, = route.ops.list_threads(10)
    thread["recipients"] = [address]
    thread["messages"][-1]["address"] = address
    assert reviewed_sender([thread], thread["key"], handle="m1") is None


@pytest.mark.parametrize("change", [
    {"is_group": True}, {"group_ambiguous": True}, {"reply_ready": False},
    {"participants_required": True}, {"messages_truncated": True}, {"reply_session": ""},
    {"sender_reply_token": "sender:other"}, {"messages": []}, {"recipients": []},
    {"recipients": ["+12025550121"]}, {"recipients": ["+12025550120", "+12025550121"]},
])
def test_no_implicit_consent_when_the_context_is_unclear(route, change):
    thread, = route.ops.list_threads(10)
    thread.update(change)
    assert reviewed_sender([thread], thread["key"], handle="m1") is None


def test_handle_must_be_current_unique_incoming_and_addressed(route):
    thread, = route.ops.list_threads(10)
    key = thread["key"]
    for handle in ("", "not-m1"):
        assert reviewed_sender([thread], key, handle=handle) is None
    for other in [thread, dict(thread, key="other"), dict(thread, aliases=[key], key="alias")]:
        assert reviewed_sender([thread, other], key, handle="m1") is None
    for field, value in [("outgoing", True), ("address", ""), ("timestamp", ""), ("handle", "")]:
        changed = deepcopy(thread)
        changed["messages"][0][field] = value
        assert reviewed_sender([changed], key, handle="m1") is None


@pytest.mark.parametrize("change", [
    "stable", "reconnect", "address", "key", "timestamp", "incoming", "outgoing",
    "group", "ambiguous", "readonly", "duplicate", "removed",
])
def test_thread_rechecked_after_queue_wait(route, change):
    displayed, = route.ops.list_threads(10)
    key = displayed["key"]
    address, token = reviewed_sender([displayed], key, handle="m1")
    assert token.startswith(REVIEW_PREFIX)
    successes, failures = [], []
    with pytest.raises(ConfirmationRequiredError):
        route.ops.send_to_thread(key, "draft", False, successes.append, failures.append,
                                 expected_group_token=token)
    assert not route.queue
    route.ops.send_to_thread(key, "draft", True, successes.append, failures.append,
                             expected_group_token=token)
    row, = route.rows
    anchor = row["messages"][0]
    if change == "reconnect":
        route.ops.sessions.map = object()  # same path, handle and timestamp
    elif change == "address":
        anchor["address"] = "+12025550121"
        row["recipients"] = [anchor["address"]]
    elif change == "key":
        row.update(key="other", aliases=[key])
    elif change == "timestamp":
        anchor["timestamp"] = "2026-10-01T12:01:00+00:00"
    elif change in {"incoming", "outgoing"}:
        row["messages"].append(dict(anchor, handle="m2", outgoing=change == "outgoing"))
    elif change == "group":
        row["is_group"] = True
    elif change == "ambiguous":
        row["group_ambiguous"] = True
    elif change == "readonly":
        row["reply_ready"] = False
    elif change == "duplicate":
        route.rows.append(dict(row, key="alternate"))
    elif change == "removed":
        route.rows.clear()
    assert not route.sent
    route.drain()
    if change == "stable":
        assert route.sent == [(address, "draft")]
        assert successes == ["/mock/transfer"] and not failures
    else:
        assert not route.sent and not successes
        assert len(failures) == 1
        assert isinstance(failures[0], (ConfirmationRequiredError, NotFoundError))


def test_real_late_group_projection_invalidates_queue(route, popups):  # noqa: F811
    incoming = popups.incoming()
    route.rows[:] = build_threads([incoming.to_dict()])
    displayed, = route.ops.list_threads(10)
    key = displayed["key"]
    _, token = reviewed_sender([displayed], key, handle=incoming.handle)
    errors = []
    route.ops.send_to_thread(key, "draft", True, pytest.fail, errors.append,
                             expected_group_token=token)
    route.rows[:] = build_threads([incoming.to_dict(), notification(incoming, "Team")])
    assert route.rows[0]["is_group"]
    route.drain()
    assert len(errors) == 1 and not route.sent


@pytest.fixture
def ui(route, monkeypatch):
    pytest.importorskip("PySide6")
    from tests.test_qt_controller import BridgeController, _apply_threads, _Backend

    controller = BridgeController(backend=_Backend(), setup=object(), subscribe=False, autostart=False)
    queued, prompts, sent = [], [], []
    monkeypatch.setattr(controller, "_run", lambda *args, **_kwargs: queued.append(args))
    controller._backend.send_to_thread = lambda *args, **kwargs: sent.append((args, kwargs))
    controller.senderConfirmationRequested.connect(lambda *args: prompts.append(args))

    def refresh():
        shown, = route.ops.list_threads(10)
        _apply_threads(controller, [Thread.from_dict(shown)])
        return shown["key"]

    return SimpleNamespace(ctrl=controller, refresh=refresh, queued=queued, prompts=prompts, sent=sent)


@pytest.mark.parametrize("address", ["+12025550120", "person@example.invalid"])
def test_only_explicit_sender_confirmation_queues_one_checked_reply(ui, route, address):
    route.rows[:] = build_threads([message(address)])
    key = ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    ui.ctrl.sendThread(key, " draft ", False, "m1")
    assert len(ui.prompts) == 1 and ui.prompts[0][3] == address
    assert not ui.queued and not ui.sent
    ui.ctrl.sendThread(key, " draft ", True)
    ui.ctrl.sendThread(key, " draft ", True)
    assert len(ui.queued) == 1
    ui.queued[0][0]()
    args, kwargs = ui.sent[0]
    assert args == (key, "draft") and kwargs["confirm_group"]
    assert kwargs["expected_group_token"].startswith(REVIEW_PREFIX)
    errors = []
    route.ops.send_to_thread(*args, success=lambda _path: None, failure=errors.append, **kwargs)
    route.drain()
    assert route.sent == [(address, "draft")] and not errors


@pytest.mark.parametrize("change", ["session", "activation", "wrong draft", "timestamp"])
def test_stale_dialog_does_not_send(ui, route, change):
    key = ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    ui.ctrl.sendThread(key, "draft", False, "m1")
    assert ui.prompts and not ui.queued
    if change == "session":
        route.ops.sessions.map = object()
        ui.refresh()
    elif change == "activation":
        ui.ctrl.messageOpenRequested.emit("m2")
    elif change == "timestamp":
        route.rows[0]["messages"][0]["timestamp"] = "2026-10-01T12:02:00+00:00"
        ui.refresh()
    ui.ctrl.sendThread(key, "changed" if change == "wrong draft" else "draft", True)
    assert not ui.queued and ui.ctrl.errorText


def test_unavailable_or_invalid_prompt_preserves_normal_manual_conversation(ui):
    key = ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    for handle, body in [("m1", " "), ("m1", "x" * (MAX_OUTGOING_BODY_BYTES + 1)), ("m2", "hi")]:
        ui.ctrl.sendThread(key, body, False, handle)
    ui.ctrl._threads[0].pop("reply_session")
    ui.ctrl.sendThread(key, "draft", False, "m1")
    assert not ui.queued and not ui.prompts
    ui.ctrl.sendThread(key, "explicit manual choice", False)
    assert len(ui.queued) == 1


def test_reconnect_during_worker_handoff_refuses_the_original_choice(route):
    shown, = route.ops.list_threads(10)
    key = shown["key"]
    _, token = reviewed_sender([shown], key, handle="m1")
    route.ops.sessions.map = object()
    with pytest.raises(ConfirmationRequiredError):
        route.ops.send_to_thread(key, "draft", True, pytest.fail, pytest.fail,
                                 expected_group_token=token)
    assert route.queue == [] and route.sent == []


@pytest.mark.parametrize("change", [
    "same", "cold", "disappeared", "reconnect", "timestamp", "address", "newer",
    "group", "failed snapshot", "status error", "disconnected",
])
def test_only_the_initial_notification_choice_can_prompt(ui, route, change):
    from blueferry.conversation_state import ConversationSnapshot
    from blueferry.models import BackendStatus

    if change != "cold":
        ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    thread, = route.rows
    original = deepcopy(thread)
    if change == "disappeared":
        ui.ctrl._apply_snapshot((ConversationSnapshot(threads=()), []))
    elif change == "reconnect":
        route.ops.sessions.map = object()
    elif change == "timestamp":
        thread["messages"][-1]["timestamp"] = "2026-10-01T12:04:00+00:00"
    elif change == "address":
        route.rows[:] = build_threads([message("+12025550121")])
    elif change == "newer":
        thread["messages"].append(dict(thread["messages"][0], handle="m2"))
    elif change == "group":
        thread["is_group"] = True
    elif change == "failed snapshot":
        ui.ctrl._apply_snapshot((ConversationSnapshot(thread_error="unavailable"), None))
    elif change == "status error":
        ui.ctrl._apply_snapshot((ConversationSnapshot(status_error="unavailable"), None))
    elif change == "disconnected":
        status = BackendStatus(daemon=True, map=False, storage_state="ready")
        snapshot = ConversationSnapshot(status=status, threads=tuple(ui.ctrl._state.threads))
        ui.ctrl._apply_snapshot((snapshot, ui.ctrl._threads))
    key = ui.refresh()
    ui.ctrl.sendThread(key, "draft", False, "m1")
    assert not ui.queued and not ui.sent
    if change == "same":
        assert len(ui.prompts) == 1
        return
    assert not ui.prompts and ui.ctrl.errorText
    # Returning the old display projection does not revive a stale choice.
    route.rows[:] = [original]
    key = ui.refresh()
    ui.ctrl.sendThread(key, "draft", False, "m1")
    assert not ui.prompts and not ui.queued
    # A deliberate manual selection still uses the ordinary composer.
    ui.ctrl.sendThread(key, "manual", False)
    assert len(ui.queued) == 1 and not ui.sent


def test_inactive_session_cannot_become_eligible_when_it_reconnects(ui, route):
    session = route.ops.sessions.map
    route.ops.sessions.map = None
    key = ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    route.ops.sessions.map = session
    ui.refresh()
    ui.ctrl.sendThread(key, "draft", False, "m1")
    assert not ui.queued and not ui.prompts


def test_manual_choice_retires_the_previous_notification(ui):
    key = ui.refresh()
    ui.ctrl.messageOpenRequested.emit("m1")
    ui.ctrl.sendThread(key, "manual", False)
    ui.ctrl.sendThread(key, "earlier", False, "m1")
    assert not ui.prompts and len(ui.queued) == 1 and not ui.sent


def test_alias_cannot_replace_an_exact_selection(route):
    shown, = route.ops.list_threads(10)
    key = shown["key"]
    alias = dict(shown, key="other", aliases=[key], messages=[])
    assert reviewed_sender([shown, alias], key, handle="m1") is None
    assert reviewed_sender([dict(shown, key="other", aliases=[key])], key, handle="m1") is None
