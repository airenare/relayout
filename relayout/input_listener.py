"""evdev + hyprctl glue: feeds real keyboard events into the hotkey detector
and typed-text buffer, and queries the compositor for the active layout.

Not unit-tested (requires real input devices) — see README for manual
verification steps. The layout-JSON parsing itself is pure and tested in
tests/test_layout_resolver.py; this module only does the I/O around it.
"""
import asyncio
import logging
import os
import time

import evdev
from evdev import ecodes

from relayout.daemon import LOOSE_TRIGGER_MARGIN
from relayout.gestures import PointerGestures
from relayout.hotkey import HotkeyDetector
from relayout.keymap import evdev_to_xkb_keycode
from relayout.output import NAME as VIRTUAL_KEYBOARD_NAME

logger = logging.getLogger(__name__)

SHIFT_KEYS = {"KEY_LEFTSHIFT", "KEY_RIGHTSHIFT"}
BACKSPACE_KEY = "KEY_BACKSPACE"
# Keys that move the caret without producing text. None of these show up
# as a decodable character (so buffer.record() would otherwise silently do
# nothing), but they invalidate "the trailing chunk is what's on screen
# right before the cursor" -- so treat them as an explicit clear.
CARET_MOVING_KEYS = {
    "KEY_UP",
    "KEY_DOWN",
    "KEY_LEFT",
    "KEY_RIGHT",
    "KEY_HOME",
    "KEY_END",
    "KEY_PAGEUP",
    "KEY_PAGEDOWN",
}

# Keys held together with these are shortcuts, not text.
SHORTCUT_MODIFIERS = {
    "KEY_LEFTCTRL", "KEY_RIGHTCTRL", "KEY_LEFTALT", "KEY_RIGHTALT",
    "KEY_LEFTMETA", "KEY_RIGHTMETA",
}
POINTER_BUTTONS = {"BTN_LEFT", "BTN_RIGHT", "BTN_MIDDLE", "BTN_TOUCH"}
SPACE_KEY = "KEY_SPACE"
CTRL_KEYS = {"KEY_LEFTCTRL", "KEY_RIGHTCTRL"}

# How long an auto-correction waits for the user to stop pressing keys.
SETTLE_S = 0.025
MAX_WAIT_S = 0.4

# How often /dev/input is checked for keyboards that appeared or vanished.
# Keys typed on a keyboard before it is opened are never seen, so a word that
# starts inside this window is only partly in the buffer: keep it short.
RESCAN_S = 0.2


def input_nodes() -> dict[str, int]:
    """The input devices present now, as path -> inode.

    Event numbers are reused, so the inode is what tells a replugged device
    from the one that was there before.
    """
    nodes: dict[str, int] = {}
    for path in evdev.list_devices():
        try:
            nodes[path] = os.stat(path).st_ino
        except OSError:
            continue  # gone between the listing and the stat
    return nodes


def open_keyboard(path: str) -> evdev.InputDevice | None:
    """Open ``path`` if it is a keyboard-capable device, else return None."""
    device = evdev.InputDevice(path)
    if device.name == VIRTUAL_KEYBOARD_NAME:
        device.close()  # our own replay device: never read it back
    elif ecodes.EV_KEY in device.capabilities():
        return device
    else:
        device.close()
    return None


def _close(device) -> None:
    try:
        device.close()
    except OSError:
        pass  # already gone


class KeyboardWatcher:
    """Keeps one reader task per keyboard as devices come and go."""

    def __init__(self, read, scan=None, open_device=None):
        self._read = read
        self._scan = scan or input_nodes
        self._open = open_device or open_keyboard
        self.readers: dict[str, tuple] = {}  # path -> (inode, task, device)
        self._ignored: dict[str, int] = {}  # not keyboards
        self._failed: set[str] = set()  # warned about, retried every scan

    def rescan(self) -> None:
        nodes = self._scan()
        for path, (inode, task, device) in list(self.readers.items()):
            if not task.done() and nodes.get(path) == inode:
                continue
            if task.done() and not task.cancelled() and task.exception():
                logger.error("reading %s failed", path, exc_info=task.exception())
            task.cancel()
            _close(device)
            del self.readers[path]
            logger.info("keyboard %s removed", path)
        self._failed &= set(nodes)
        for path, inode in nodes.items():
            if path in self.readers or self._ignored.get(path) == inode:
                continue
            # One device we cannot open (not in the `input` group yet, or udev
            # has not set its permissions) must not stop the others.
            try:
                device = self._open(path)
            except OSError as exc:
                if path not in self._failed:
                    self._failed.add(path)
                    logger.warning("could not open input device %s: %s", path, exc)
                continue
            self._failed.discard(path)
            if device is None:
                self._ignored[path] = inode
                continue
            task = asyncio.create_task(self._read(device))
            self.readers[path] = (inode, task, device)
            logger.info("keyboard %s attached (%s)", path, getattr(device, "name", "?"))

    def close(self) -> None:
        for _, task, device in self.readers.values():
            task.cancel()
            _close(device)
        self.readers.clear()


def _key_name_for(code: int) -> str | None:
    """Look up an evdev keycode's name, tolerating vendor-specific codes.

    evdev.categorize() raises KeyError for a code it doesn't recognize
    (confirmed: several devices on this machine -- power/sleep buttons, a
    gaming mouse/keyboard combo -- emit exactly those). Reading the table
    directly and treating a miss as "ignore this key" keeps one odd device
    from taking down the whole listener.
    """
    name = ecodes.KEY.get(code)
    if isinstance(name, list):
        return name[0]
    return name


async def wait_for_quiet(held, epoch_now, started,
                         max_wait: float = None, settle: float = None) -> bool:
    """Wait until no key at all is held, so replayed keys are not shifted.

    A physically held Shift (the second tap of the double-Shift hotkey, or the
    Shift of a trailing ``?``) would capitalise every replayed key. Returns
    False, and the correction is dropped, if another key is typed meanwhile
    (``epoch_now() != started``) or something is still held at the deadline.
    """
    max_wait = MAX_WAIT_S if max_wait is None else max_wait
    settle = SETTLE_S if settle is None else settle
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while loop.time() < deadline:
        if epoch_now() != started:
            return False
        if not held:
            await asyncio.sleep(settle)
            return epoch_now() == started and not held
        await asyncio.sleep(0.01)
    return False


async def run(daemon, lookup, hotkey: HotkeyDetector) -> None:
    pair = daemon.layout_pair
    buffer = daemon.buffer
    held: set[str] = set()
    # Bumped by every text key press; a pending auto-correction is dropped
    # if it changes, because the user has already typed past the word.
    epoch = 0
    pointer = PointerGestures()

    def stamp() -> tuple[int, int]:
        """What must stay the same until a correction runs: no other key was
        typed, and focus has not moved to another window."""
        return (epoch, daemon.focus_serial)

    async def auto_correct_when_idle(
        chunk, spaces: int, started: tuple[int, int], extra_margin: float = 0.0
    ) -> None:
        if await wait_for_quiet(held, stamp, started):
            daemon.auto_correct(chunk, spaces, extra_margin, started[1])

    async def correct_when_idle(started: tuple[int, int]) -> None:
        if await wait_for_quiet(held, stamp, started):
            daemon.correct(started[1])

    async def read_device(device: evdev.InputDevice):
        nonlocal epoch
        mine: set[str] = set()  # keys this device is holding down
        try:
            async for event in device.async_read_loop():
                if event.type in (ecodes.EV_REL, ecodes.EV_ABS):
                    if "BTN_LEFT" in held:
                        pointer.moved(abs(event.value) if event.type == ecodes.EV_REL else 1)
                    continue
                if event.type != ecodes.EV_KEY:
                    continue
                # value: 0 = up, 1 = down, 2 = autorepeat (held key)
                event_type = {0: "up", 1: "down", 2: "repeat"}.get(event.value)
                if event_type is None:
                    continue

                key_name = _key_name_for(event.code)
                if key_name is None:
                    continue  # unrecognized/vendor-specific code, ignore safely

                if event_type == "down":
                    held.add(key_name)
                    mine.add(key_name)
                elif event_type == "up":
                    held.discard(key_name)
                    mine.discard(key_name)

                if key_name in POINTER_BUTTONS:
                    now = time.monotonic()
                    if event_type == "down":
                        buffer.clear()
                        daemon.key_typed()
                        epoch += 1
                        if key_name == "BTN_LEFT":
                            pointer.down(now)
                    elif event_type == "up" and key_name == "BTN_LEFT":
                        if pointer.up():  # a drag, or a double/triple click
                            daemon.arm_selection()
                    continue

                # Autorepeat only feeds the buffer's "still typing" signal
                # below, never the hotkey -- otherwise holding the trigger
                # key down would fire it repeatedly.
                if event_type == "down" and hotkey.feed(
                    key_name, "down", time.monotonic()
                ):
                    # Runs once the keys are released: the second tap is still
                    # holding Shift, which would capitalise the replayed word.
                    asyncio.create_task(correct_when_idle(stamp()))
                    continue

                if event_type not in ("down", "repeat"):
                    continue
                if key_name in SHIFT_KEYS or key_name in SHORTCUT_MODIFIERS:
                    continue  # modifiers alone neither type nor move the caret

                epoch += 1
                daemon.key_typed()

                if daemon.locked():
                    buffer.clear()  # lock screen: never keep what is typed there
                    continue

                # Shift+arrows/Home/End and Ctrl+A leave a selection behind.
                selects = (key_name in CARET_MOVING_KEYS and held & SHIFT_KEYS) or (
                    key_name == "KEY_A" and held & CTRL_KEYS
                )

                if held & SHORTCUT_MODIFIERS:
                    buffer.clear()  # Ctrl+A, Super+Enter...: not text
                    if selects:
                        daemon.arm_selection()
                    continue

                if key_name == BACKSPACE_KEY:
                    buffer.backspace()
                    continue

                if key_name in CARET_MOVING_KEYS:
                    buffer.clear()
                    if selects:
                        daemon.arm_selection()
                    continue

                layout = lookup.get()
                xkb_keycode = evdev_to_xkb_keycode(event.code)
                level = 1 if held & SHIFT_KEYS else 0
                table = pair.table_for(layout)
                chars = table.get(xkb_keycode)
                displayed_char = (
                    chars[level] if chars and level < len(chars) else None
                )
                buffer.record(
                    xkb_keycode, level, layout, displayed_char, time.monotonic()
                )

                if event_type != "down":
                    continue
                if key_name == SPACE_KEY:
                    chunk, spaces = buffer.last_word()
                    margin = 0.0
                else:
                    kind = pair.boundary_kind(xkb_keycode, level, layout)
                    if kind is None:
                        continue
                    chunk, spaces = buffer.last_word()
                    margin = LOOSE_TRIGGER_MARGIN if kind == "loose" else 0.0
                if chunk:
                    asyncio.create_task(
                        auto_correct_when_idle(chunk, spaces, stamp(), margin)
                    )
        except OSError as exc:
            logger.warning("input device %s disconnected: %s", device.path, exc)
        finally:
            # No key-up will ever arrive from a vanished device, and a key
            # stuck in `held` would block every later correction.
            if mine:
                held.difference_update(mine)
                buffer.clear()

    watcher = KeyboardWatcher(read_device)
    watcher.rescan()
    if not watcher.readers:
        raise RuntimeError(
            "no keyboard input devices could be opened under /dev/input -- "
            "is this user in the 'input' group? (re-login after usermod -aG input)"
        )
    try:
        while True:
            await asyncio.sleep(RESCAN_S)
            watcher.rescan()
    finally:
        watcher.close()
