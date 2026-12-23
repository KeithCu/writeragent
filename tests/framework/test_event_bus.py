import gc
from plugin.framework.event_bus import EventBus, get_event_bus

def test_subscribe_emit():
    bus = EventBus()
    received = []

    def handler(event_data):
        received.append(event_data)

    bus.subscribe("test:event", handler)
    bus.emit("test:event", event_data="hello")

    assert received == ["hello"]

def test_unsubscribe():
    bus = EventBus()
    received = []

    def handler(event_data=None):
        received.append(event_data)

    bus.subscribe("test:event", handler)
    bus.unsubscribe("test:event", handler)
    bus.emit("test:event", event_data="hello")

    assert received == []

def test_weakref_subscribe():
    bus = EventBus()
    received = []

    class Target:
        def handler(self, event_data):
            received.append(event_data)

    target = Target()
    bus.subscribe("test:event", target.handler, weak=True)

    bus.emit("test:event", event_data="first")
    assert received == ["first"]

    target = None
    gc.collect()

    bus.emit("test:event", event_data="second")
    assert received == ["first"] # unchanged

def test_get_event_bus_singleton():
    bus1 = get_event_bus()
    bus2 = get_event_bus()
    assert bus1 is bus2

def test_emit_swallows_exception():
    bus = EventBus()
    received = []

    def bad_handler():
        raise RuntimeError("failed")

    def good_handler():
        received.append("good")

    bus.subscribe("test:event", bad_handler)
    bus.subscribe("test:event", good_handler)

    bus.emit("test:event")

    # Exception was swallowed, good handler still ran
    assert received == ["good"]

def test_emit_no_subscribers():
    bus = EventBus()
    # Should simply return without error
    bus.emit("nonexistent:event", data=123)

def test_unsubscribe_nonexistent_event():
    bus = EventBus()
    def handler():
        pass

    # Should simply return without error
    bus.unsubscribe("nonexistent:event", handler)

def test_unsubscribe_nonexistent_handler():
    bus = EventBus()
    called: list[int] = []

    def handler1():
        called.append(1)

    def handler2():
        called.append(2)

    bus.subscribe("test:event", handler1)
    # Should simply return without error, not touching handler1
    bus.unsubscribe("test:event", handler2)

    bus.emit("test:event")
    assert called == [1]

def test_multiple_subscribers():
    bus = EventBus()
    received1 = []
    received2 = []

    def handler1(event_data):
        received1.append(event_data)

    def handler2(event_data):
        received2.append(event_data)

    bus.subscribe("test:event", handler1)
    bus.subscribe("test:event", handler2)

    bus.emit("test:event", event_data="hello")

    assert received1 == ["hello"]
    assert received2 == ["hello"]


def test_unsubscribe_bound_method_without_stashing():
    """Bound methods are new objects each access; unsubscribe must still match."""
    bus = EventBus()
    received = []

    class Target:
        def handler(self, event_data=None):
            received.append(event_data)

    target = Target()
    bus.subscribe("test:event", target.handler)
    bus.unsubscribe("test:event", target.handler)
    bus.emit("test:event", event_data="hello")
    assert received == []


def test_unsubscribe_weak_bound_method_without_stashing():
    bus = EventBus()
    received = []

    class Target:
        def handler(self, event_data=None):
            received.append(event_data)

    target = Target()
    bus.subscribe("test:event", target.handler, weak=True)
    bus.unsubscribe("test:event", target.handler)
    bus.emit("test:event", event_data="hello")
    assert received == []


def test_emit_drops_reentrant_same_event():
    """Same-thread nested emit of the same name must not re-enter subscribers.

    That is the sidebar hang: config:changed -> setText -> save ->
    config:changed. Raising from emit would be swallowed by the outer emit's
    except Exception, so we drop and warn instead.
    """
    bus = EventBus()
    calls = []

    def handler():
        calls.append("enter")
        bus.emit("test:event")
        calls.append("after-nested")

    bus.subscribe("test:event", handler)
    bus.emit("test:event")
    assert calls == ["enter", "after-nested"]


def test_config_changed_reentry_allows_a_different_key():
    bus = EventBus()
    seen = []

    def handler(key, value=None, old_value=None, ctx=None):
        seen.append(key)
        if key == "a":
            bus.emit("config:changed", key="b", value=1)
            bus.emit("config:changed", key="a", value=2)

    bus.subscribe("config:changed", handler)
    bus.emit("config:changed", key="a", value=0)
    assert seen == ["a", "b"]


def test_config_changed_reentry_allows_a_different_batch():
    bus = EventBus()
    seen = []

    def handler(key, keys=(), ctx=None):
        seen.append(tuple(keys))
        if tuple(keys) == ("a",):
            bus.emit("config:changed", key="", keys=("b",), ctx=None)
            bus.emit("config:changed", key="", keys=("a",), ctx=None)

    bus.subscribe("config:changed", handler)
    bus.emit("config:changed", key="", keys=("a",), ctx=None)
    assert seen == [("a",), ("b",)]


def test_emit_allows_nested_different_event():
    bus = EventBus()
    order = []

    def outer():
        order.append("outer")
        bus.emit("inner:event")

    def inner():
        order.append("inner")

    bus.subscribe("outer:event", outer)
    bus.subscribe("inner:event", inner)
    bus.emit("outer:event")
    assert order == ["outer", "inner"]


def test_subscribe_during_emit_is_not_in_current_fanout():
    """Snapshot: a handler subscribed mid-emit must wait for the next emit."""
    bus = EventBus()
    order = []

    def late():
        order.append("late")

    def first():
        order.append("first")
        bus.subscribe("test:event", late)

    bus.subscribe("test:event", first)
    bus.emit("test:event")
    assert order == ["first"]
    bus.emit("test:event")
    assert order == ["first", "first", "late"]


def test_unsubscribe_during_emit_still_runs_current_snapshot():
    """Snapshot: unsubscribing the current handler does not abort this emit."""
    bus = EventBus()
    calls = []

    def handler():
        calls.append("run")
        bus.unsubscribe("test:event", handler)

    bus.subscribe("test:event", handler)
    bus.emit("test:event")
    assert calls == ["run"]
    bus.emit("test:event")
    assert calls == ["run"]


def test_emit_allows_sequential_same_event():
    bus = EventBus()
    calls = []

    def handler():
        calls.append(1)

    bus.subscribe("test:event", handler)
    bus.emit("test:event")
    bus.emit("test:event")
    assert calls == [1, 1]


def test_weakref_subscribe_callable():
    bus = EventBus()
    received = []

    def make_handler():
        def _handler(event_data):
            received.append(event_data)
        return _handler

    handler = make_handler()
    bus.subscribe("test:event", handler, weak=True)
    bus.emit("test:event", event_data="first")
    assert received == ["first"]

    del handler
    gc.collect()

    bus.emit("test:event", event_data="second")
    assert received == ["first"]


def test_get_event_bus_reuses_bus_with_same_qualified_name():
    """Two EventBus classes with the same qualified name must share one bus.

    A second import defines a new class object. Matching only ``isinstance`` against
    the class from this import would miss the stored bus and overwrite it.
    """
    import sys

    class FirstBus:
        pass

    # Same qualified name as EventBus, different class object (as produced by
    # a second import). get_event_bus() must still reuse the stored instance.
    FirstBus.__module__ = EventBus.__module__
    FirstBus.__qualname__ = EventBus.__qualname__
    saved = getattr(sys, "_writeragent_event_bus", None)
    stored = FirstBus()
    try:
        setattr(sys, "_writeragent_event_bus", stored)
        assert get_event_bus() is stored
    finally:
        if saved is None:
            delattr(sys, "_writeragent_event_bus")
        else:
            setattr(sys, "_writeragent_event_bus", saved)



def test_subscribe_weak_builtin_inline_survives_gc():
    """Inline builtin method (``d.update``) with ``weak=True`` must still run after GC.

    ``WeakMethod`` rejects builtins; a ``weakref.ref`` on the temporary bound method
    dies only when nothing else holds it. Production callers subscribe inline
    without stashing the method object.
    """
    bus = EventBus()
    d: dict[str, int] = {}
    bus.subscribe("test:event", d.update, weak=True)
    gc.collect()
    bus.emit("test:event", x=1)
    assert d == {"x": 1}


def test_subscribe_weak_slots_method_inline_survives_gc():
    """A method on an instance with no ``__weakref__`` must still run after GC.

    WeakMethod cannot reference the instance. ``weakref.ref`` of the
    temporary bound method dies even while the caller still holds the instance.
    """
    bus = EventBus()
    received = []

    class Slotted:
        __slots__ = ()

        def handler(self, event_data=None):
            received.append(event_data)

    target = Slotted()
    bus.subscribe("test:event", target.handler, weak=True)
    gc.collect()
    bus.emit("test:event", event_data="ok")
    assert received == ["ok"]


def test_unsubscribe_builtin_does_not_drop_sibling():
    """``append`` and ``clear`` on one list are different callbacks.

    Both have ``__self__`` and neither has ``__func__``. Treating missing
    ``__func__`` as equality would unsubscribe both ``append`` and ``clear``.
    """
    bus = EventBus()
    items: list[int] = []
    bus.subscribe("test:event", items.append, weak=True)
    bus.subscribe("test:event", items.clear, weak=True)
    bus.unsubscribe("test:event", items.append)
    remaining = [bus._deref(entry) for entry in bus._subscribers["test:event"]]
    assert remaining == [items.clear]


def test_subscribe_weak_method_wrapper_falls_back_to_strong_ref():
    """method-wrapper has __self__, and neither WeakMethod nor weakref.ref accepts it."""
    bus = EventBus()
    d: dict[str, int] = {}
    bus.subscribe("test:event", d.__init__, weak=True)
    gc.collect()
    bus.emit("test:event", x=1)
    assert d == {"x": 1}


def test_weakref_cleanup_while_lock_held_does_not_deadlock():
    """GC of a cyclic weak subscriber while the bus lock is held must not hang,
    and the dead entry is pruned by the next emit.

    The bus has no weakref callback (see ``EventBus.__init__``); the lock is an
    ``RLock``, so this test alone would not catch one being added back.
    """
    import threading

    bus = EventBus()

    class Cyclic:
        def handler(self, **_kwargs):
            pass

    node = Cyclic()
    node.cycle = node
    bus.subscribe("gone", node.handler, weak=True)
    del node

    done = threading.Event()
    deadlock_guard_s = 30.0

    def _collect_while_held():
        with bus._lock:
            # Collect gen 0 first so a normal run avoids scanning a large gen-2
            # heap; fall back to full GC only if node was already promoted.
            gc.collect(0)
            entries = bus._subscribers.get("gone", [])
            if any(bus._deref(entry) is not None for entry in entries):
                gc.collect()
        done.set()

    worker = threading.Thread(target=_collect_while_held, daemon=True)
    worker.start()
    assert done.wait(deadlock_guard_s), "weakref cleanup deadlocked on the bus lock"
    worker.join(timeout=deadlock_guard_s)
    assert not worker.is_alive()
    bus.emit("gone")
    assert bus._subscribers.get("gone") == []


def test_subscribe_weak_python_method_stays_weakmethod():
    bus = EventBus()
    received: list[object] = []

    class Target:
        def handler(self, event_data=None):
            received.append(event_data)

    target = Target()
    bus.subscribe("test:event", target.handler, weak=True)
    del target
    gc.collect()
    bus.emit("test:event", event_data="after")
    assert received == []


def test_emit_positional_only_payload_keys_event_and_self():
    bus = EventBus()
    received = {}

    def handler(**data):
        received.update(data)

    bus.subscribe("x", handler)
    bus.emit("x", event="payload", self="also")
    assert received == {"event": "payload", "self": "also"}


def test_has_subscribers_false_for_dead_weak_subscriber():
    bus = EventBus()

    class Target:
        def handler(self, **_kwargs):
            pass

    target = Target()
    bus.subscribe("gone", target.handler, weak=True)
    assert bus.has_subscribers("gone") is True
    target = None
    gc.collect()
    assert bus.has_subscribers("gone") is False


def test_event_bus_listener_and_emit():
    from unittest.mock import MagicMock

    ctx = MagicMock()
    called = []
    bus = get_event_bus()

    def my_callback(ctx=None, **kwargs):
        called.append(ctx)

    bus.subscribe("config:changed", my_callback)
    try:
        bus.emit("config:changed", ctx=ctx)
        assert len(called) == 1
        assert called[0] == ctx

        def bad_callback(**kwargs):
            raise ValueError("Simulated error")

        bus.subscribe("config:changed", bad_callback)
        bus.emit("config:changed", ctx=ctx)
        assert len(called) == 2
    finally:
        bus.unsubscribe("config:changed", my_callback)
        bus.unsubscribe("config:changed", bad_callback)
