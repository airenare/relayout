"""Keyboards that come and go while the daemon is running, with fake devices."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from evdev import ecodes

from relayout import input_listener
from relayout.input_listener import KeyboardWatcher

UNPLUG = object()


class FakeDevice:
    def __init__(self, path):
        self.path = path
        self.closed = False
        self.events = asyncio.Queue()

    def press(self, code, value=1):
        self.events.put_nowait(
            SimpleNamespace(type=ecodes.EV_KEY, code=code, value=value)
        )

    def unplug(self):
        self.events.put_nowait(UNPLUG)

    async def async_read_loop(self):
        while True:
            event = await self.events.get()
            if event is UNPLUG:
                raise OSError(19, "No such device")
            yield event

    def close(self):
        self.closed = True


class Bus:
    """Stands in for /dev/input: path -> inode, and the devices behind them."""

    def __init__(self):
        self.nodes = {}
        self.devices = {}
        self.not_keyboards = set()
        self.unreadable = set()
        self.opened = []
        self._inode = 0

    def plug(self, path):
        self._inode += 1
        self.nodes[path] = self._inode
        self.devices[path] = FakeDevice(path)
        return self.devices[path]

    def unplug(self, path):
        del self.nodes[path]
        self.devices[path].unplug()

    def scan(self):
        return dict(self.nodes)

    def open(self, path):
        self.opened.append(path)
        if path in self.unreadable:
            raise PermissionError(13, "Permission denied")
        if path in self.not_keyboards:
            return None
        return self.devices[path]


async def tick():
    for _ in range(5):
        await asyncio.sleep(0)


def watcher_for(bus, seen):
    async def read(device):
        seen.append(device.path)
        async for _ in device.async_read_loop():
            pass

    return KeyboardWatcher(read, bus.scan, bus.open)


def test_keyboard_plugged_in_later_is_read_once():
    async def scenario():
        bus, seen = Bus(), []
        bus.plug("/dev/input/event0")
        watcher = watcher_for(bus, seen)
        watcher.rescan()
        await tick()
        bus.plug("/dev/input/event26")
        watcher.rescan()
        watcher.rescan()
        await tick()
        watcher.close()
        return seen, bus.opened

    seen, opened = asyncio.run(scenario())
    assert seen == ["/dev/input/event0", "/dev/input/event26"]
    assert opened == seen


def test_non_keyboards_are_not_reopened_on_every_scan():
    async def scenario():
        bus = Bus()
        bus.plug("/dev/input/event5")
        bus.not_keyboards.add("/dev/input/event5")
        watcher = watcher_for(bus, [])
        watcher.rescan()
        watcher.rescan()
        return bus.opened

    assert asyncio.run(scenario()) == ["/dev/input/event5"]


def test_node_that_is_not_readable_yet_is_retried():
    async def scenario():
        bus, seen = Bus(), []
        bus.plug("/dev/input/event26")
        bus.unreadable.add("/dev/input/event26")  # udev has not set the group yet
        watcher = watcher_for(bus, seen)
        watcher.rescan()
        bus.unreadable.clear()
        watcher.rescan()
        await tick()
        watcher.close()
        return seen

    assert asyncio.run(scenario()) == ["/dev/input/event26"]


def test_replugged_keyboard_on_the_same_path_is_reopened():
    async def scenario():
        bus, seen = Bus(), []
        first = bus.plug("/dev/input/event26")
        watcher = watcher_for(bus, seen)
        watcher.rescan()
        await tick()
        bus.unplug("/dev/input/event26")
        second = bus.plug("/dev/input/event26")  # same path before any rescan
        watcher.rescan()
        await tick()
        watcher.close()
        return seen, first.closed, second.closed

    seen, first_closed, second_closed = asyncio.run(scenario())
    assert seen == ["/dev/input/event26"] * 2
    assert first_closed and second_closed


def test_unplugging_with_a_key_held_does_not_block_corrections(monkeypatch):
    """Shift held on a keyboard that vanishes must not stay "held" forever."""
    bus = Bus()
    corrected = []

    daemon = SimpleNamespace(
        layout_pair=SimpleNamespace(
            table_for=lambda layout: {}, boundary_kind=lambda *a: None
        ),
        buffer=SimpleNamespace(
            clear=lambda: None,
            record=lambda *a: None,
            last_word=lambda: ("chunk", 1),
        ),
        focus_serial=0,
        key_typed=lambda: None,
        locked=lambda: False,
        arm_selection=lambda: None,
        auto_correct=lambda *a: corrected.append(a),
    )
    lookup = SimpleNamespace(get=lambda: "us")
    hotkey = SimpleNamespace(feed=lambda *a: False)
    monkeypatch.setattr(input_listener, "input_nodes", bus.scan)
    monkeypatch.setattr(input_listener, "open_keyboard", bus.open)
    monkeypatch.setattr(input_listener, "RESCAN_S", 0.01)

    async def scenario():
        old = bus.plug("/dev/input/event0")
        task = asyncio.create_task(input_listener.run(daemon, lookup, hotkey))
        await tick()
        old.press(ecodes.KEY_LEFTSHIFT)
        await tick()
        bus.unplug("/dev/input/event0")
        new = bus.plug("/dev/input/event26")
        await asyncio.sleep(0.05)
        new.press(ecodes.KEY_SPACE)
        new.press(ecodes.KEY_SPACE, 0)
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert len(corrected) == 1


def test_startup_without_any_keyboard_still_fails_loudly(monkeypatch):
    monkeypatch.setattr(input_listener, "input_nodes", dict)
    daemon = SimpleNamespace(layout_pair=None, buffer=None)
    try:
        asyncio.run(input_listener.run(daemon, None, None))
    except RuntimeError as exc:
        assert "input" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_new_keyboards_are_found_quickly():
    """Keys typed before a keyboard is opened are lost, so the blind window is short."""
    assert input_listener.RESCAN_S <= 0.25


def test_keyboards_coming_and_going_are_logged(caplog):
    async def scenario():
        bus = Bus()
        bus.plug("/dev/input/event26")
        watcher = watcher_for(bus, [])
        watcher.rescan()
        await tick()
        bus.unplug("/dev/input/event26")
        watcher.rescan()
        await tick()
        watcher.close()

    with caplog.at_level("INFO", logger="relayout.input_listener"):
        asyncio.run(scenario())
    text = caplog.text
    assert "keyboard /dev/input/event26 attached" in text
    assert "keyboard /dev/input/event26 removed" in text


def test_corrections_are_logged_by_size_never_by_text(caplog):
    from relayout.buffer import TypedTextBuffer
    from relayout.daemon import Daemon
    from relayout.keymap import LayoutPair

    pair = LayoutPair("us", "ru")
    buf = TypedTextBuffer()
    for t, (code, ch) in enumerate([(35, "h"), (31, "i")]):  # h, i on the US layout
        buf.record(keycode=code, level=0, active_layout="us", displayed_char=ch, timestamp=float(t))
    daemon = Daemon(pair, buf)
    from unittest.mock import patch

    with caplog.at_level("INFO", logger="relayout.daemon"), \
         patch("relayout.daemon.selection.read_primary_selection", return_value=""), \
         patch("relayout.daemon.inject.type_text"), \
         patch("relayout.daemon.inject.send_backspaces"):
        daemon.correct()
    assert "corrected 2 keys + 0 spaces us->ru (hotkey" in caplog.text
    assert "hi" not in caplog.text.replace("hotkey", "")


# --- bar widget: manual restart -----------------------------------------------


def test_widget_has_a_restart_button_that_works_while_the_daemon_is_down():
    qml = (Path(__file__).resolve().parent.parent / "BarWidget.qml").read_text()
    # absolute path, fixed arguments, no shell
    assert '["/usr/bin/systemctl", "--user", "restart", "relayout.service"]' in qml
    block = qml[qml.index("id: restartButton"):]
    block = block[:block.index("}")]
    assert "daemonUp" not in block.split("onClicked")[0].replace("text:", "")
    assert "visible:" not in block
