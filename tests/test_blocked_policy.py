"""Exercise real application wiring against a private asynchronous bus double."""
from types import SimpleNamespace

import dbus
import pytest

from blueferry import daemon


class PermissionBus:
    def __init__(self, value):
        self.path = value.bearers.device_path
        self.pending = []
        self.callbacks = {}
        self.removed = []

    def add_signal_receiver(self, callback, **filters):
        signal = filters["signal_name"]
        if signal == "PropertiesChanged":
            assert filters["arg0"] == "org.bluez.Device1"
            assert filters["path"] == self.path
        self.callbacks[signal] = callback
        return SimpleNamespace(remove=lambda: self.removed.append(signal))

    def call_async(self, name, path, iface, method, sig, args, ok, fail, *, timeout):
        assert name == "org.bluez" and path == self.path
        assert iface == "org.freedesktop.DBus.Properties"
        assert (method, sig, args) == ("Get", "ss", ("org.bluez.Device1", "Blocked"))
        assert timeout == 0.25
        assert len(self.callbacks) == 3
        self.pending.append((ok, fail))

    def respond(self, result):
        ok, fail = self.pending.pop(0)
        (fail if isinstance(result, Exception) else ok)(result)


def setup(make_daemon, monkeypatch):
    value = make_daemon()
    bus = PermissionBus(value)
    monkeypatch.setattr(daemon, "get_system_bus", lambda: bus)
    return value, bus


@pytest.mark.parametrize(
    "blocked",
    [dbus.Boolean(True), True, None, 0, 1, "false", dbus.exceptions.DBusException(), OSError()],
)
def test_only_explicit_false_allows_an_outbound_attempt(make_daemon, monkeypatch, blocked):
    instance, bus = setup(make_daemon, monkeypatch)
    gates = (instance.bearers, instance.profiles, instance.phone_audio_route)
    assert all(not target._allow_connect() for target in gates)
    assert len(bus.pending) == 1
    bus.respond(blocked)
    assert all(not target._allow_connect() for target in gates)
    assert len(bus.pending) == 1
    bus.respond(dbus.Boolean(False))
    assert all(target._allow_connect() for target in gates)
    instance._phone_permission.poll()
    assert not instance._phone_allows_connect()
    bus.respond(OSError())
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert all(target._allow_connect() for target in gates)


@pytest.mark.parametrize("event", ["blocked", "invalidated", "owner", "removed", "stop"])
def test_late_reply_cannot_reopen_a_revoked_grant(make_daemon, monkeypatch, event):
    instance, bus = setup(make_daemon, monkeypatch)
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()
    instance._phone_permission.poll()
    signals = bus.callbacks
    if event == "owner":
        signals["NameOwnerChanged"]("org.bluez", "old", "new")
    elif event == "removed":
        signals["InterfacesRemoved"](bus.path, ["org.bluez.Device1"])
    elif event == "stop":
        instance._phone_permission.stop()
    else:
        signals["PropertiesChanged"](
            "org.bluez.Device1", {"Blocked": True} if event == "blocked" else {},
            ["Blocked"] if event == "invalidated" else [],
        )
    bus.respond(False)
    assert not instance._phone_allows_connect()
    if event == "stop":
        assert len(bus.removed) == 3 and not bus.pending
    else:
        bus.respond(False)
        assert instance._phone_allows_connect()


def test_signal_revocation_even_with_a_current_grant(make_daemon, monkeypatch):
    instance, bus = setup(make_daemon, monkeypatch)
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()
    changed = bus.callbacks["PropertiesChanged"]
    changed("org.bluez.Device1", {"Blocked": True}, [])
    assert not instance._phone_allows_connect()
    changed("org.bluez.Device1", {"Blocked": False}, [])
    bus.respond(False)  # delayed response to the pre-signal read
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()


def test_expiry_timeout_and_health_fail_closed(make_daemon, monkeypatch):
    instance, bus = setup(make_daemon, monkeypatch)
    now = 10.0
    monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: now))
    assert not instance._phone_allows_connect()
    now += 0.251
    bus.respond(False)
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()
    now += 5.0
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()
    instance.bluez_health = SimpleNamespace(unresponsive=True)
    assert not instance._phone_allows_connect()
    assert not bus.pending


def test_blocked_start_then_async_unblock(make_daemon, monkeypatch):
    instance, bus = setup(make_daemon, monkeypatch)
    monkeypatch.setattr(daemon, "bond_status", lambda *a, **kw: True)
    instance.recovery = SimpleNamespace(
        active=False, start=lambda: None, adapter=SimpleNamespace(
            restore_pending=False, cleanup_pending=False,
        ),
    )
    instance.phone_audio = SimpleNamespace(remove=lambda: None)
    timers, cancelled, immediate, started = [], [], [], []

    def start():
        started.append(True)
        raise RuntimeError("stop before adapter operation")

    instance.adapter_class = SimpleNamespace(start=start)
    monkeypatch.setattr(instance, "_emit_status", lambda: None)
    monkeypatch.setattr(daemon.GLib, "timeout_add_seconds",
                        lambda delay, fn: timers.append((delay, fn)) or len(timers))
    monkeypatch.setattr(daemon.GLib, "source_remove", cancelled.append)
    monkeypatch.setattr(daemon.GLib, "idle_add", lambda fn: immediate.append(fn) or 42)
    instance._initialize_bluetooth()
    assert timers == [(15, instance._initialize)] and not started
    bus.respond(True)
    assert not immediate and not cancelled
    assert timers[0][1]() is False
    assert timers == [(15, instance._initialize)] * 2 and not started
    bus.respond(False)
    assert cancelled == [2] and immediate == [instance._initialize]
    assert instance._initialization_retry_id == 42
    with pytest.raises(RuntimeError, match="stop before adapter operation"):
        instance._initialize_bluetooth()
    assert started == [True]


def test_abandoned_read_can_retry_but_cannot_grant_access(make_daemon, monkeypatch):
    instance, bus = setup(make_daemon, monkeypatch)
    now = 50.0
    monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: now))
    assert not instance._phone_allows_connect()
    now += 0.251
    assert not instance._phone_allows_connect()
    assert len(bus.pending) == 2
    bus.respond(False)
    assert not instance._phone_allows_connect()
    bus.respond(False)
    assert instance._phone_allows_connect()


@pytest.mark.private_dbus
def test_isolated_property_and_live_signal(monkeypatch):
    """Drive only a synthetic org.bluez object on the explicitly isolated test bus."""
    import os
    import time

    import dbus.bus
    import dbus.service
    from gi.repository import GLib

    address = os.environ["BLUEFERRY_TEST_DBUS_ADDRESS"]
    assert address and address == os.environ["DBUS_SESSION_BUS_ADDRESS"]
    assert address == os.environ["DBUS_SYSTEM_BUS_ADDRESS"]
    service = dbus.bus.BusConnection(address)
    client = dbus.bus.BusConnection(address)
    monkeypatch.setattr(daemon, "get_system_bus", lambda: client)

    class Device(dbus.service.Object):
        blocked = True

        @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v")
        def Get(self, interface, name):
            assert (interface, name) == ("org.bluez.Device1", "Blocked")
            return dbus.Boolean(self.blocked)

        @dbus.service.signal("org.freedesktop.DBus.Properties", signature="sa{sv}as")
        def PropertiesChanged(self, interface, changed, invalidated):
            pass

    def dispatch(done):
        deadline = time.monotonic() + 3.0
        context = GLib.MainContext.default()
        while not done():
            assert time.monotonic() < deadline
            if not context.iteration(False):
                time.sleep(0.005)

    path = "/test/phone"
    owner = dbus.service.BusName("org.bluez", bus=service, do_not_queue=True)
    device = Device(owner, path)
    ready = []
    policy = daemon._PhonePermission(path, lambda: ready.append(True))
    try:
        assert not policy.allowed()
        dispatch(lambda: policy._pending is None)
        assert not ready and policy._expires == 0.0
        device.blocked = False
        policy.poll()
        dispatch(lambda: ready)
        assert policy.allowed()
        device.blocked = True
        device.PropertiesChanged("org.bluez.Device1", {"Blocked": dbus.Boolean(True)}, [])
        dispatch(lambda: policy._expires == 0.0)
        assert not policy.allowed()
        dispatch(lambda: policy._pending is None)
        assert ready == [True]
    finally:
        policy.stop()
        device.remove_from_connection()
        del device, owner
        client.close()
        service.close()

@pytest.mark.parametrize("hidden", [False, True])
def test_local_reply_notice_keeps_privacy_and_returns_immediately(hidden):
    from blueferry.sinks import libnotify as module

    calls = []
    sink = SimpleNamespace(
        _policy=lambda: module.NO_NOTIFICATIONS if hidden else "enabled",
        _notif=SimpleNamespace(Notify=lambda *a, **kw: calls.append((a, kw))),
    )
    module.LibnotifySink.handle_message_reply_failed(sink, unknown_outcome=True)
    if hidden:
        assert not calls
        return
    assert len(calls)==1
    args, handlers = calls[0]
    assert args[4] == "Check Messages on your iPhone before retrying."
    handlers["reply_handler"](1)
    handlers["error_handler"](dbus.exceptions.DBusException())
