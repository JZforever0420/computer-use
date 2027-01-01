"""Physical Windows input for a verified target, independent of the host application.

Coordinates are signed desktop pixels. The caller owns window/permission policy.
Only inputs pressed by this engine are ever released by it.
"""

from __future__ import annotations

import ctypes
import itertools
import math
import sys
import threading
import time
from collections.abc import Callable

Point = tuple[int, int]
Guard = Callable[[], None]
Wait = Callable[[float], None]

_ALIASES = {
    "control": "ctrl",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "super": "win",
    "windows": "win",
    "meta": "win",
    "winleft": "win",
    "winright": "win",
    "ctrlleft": "ctrl",
    "ctrlright": "ctrl",
    "shiftleft": "shift",
    "shiftright": "shift",
    "altleft": "alt",
    "altright": "alt",
    " ": "space",
    "page_up": "pageup",
    "page_down": "pagedown",
}
_MODIFIERS = ("ctrl", "alt", "shift", "win")
_CLICKS = {
    "click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}
_WHEEL = {"up": (False, 1), "down": (False, -1), "left": (True, -1), "right": (True, 1)}


def normalize_keys(keys: list[str]) -> list[str]:
    """Accept key-name arrays and a single Ctrl+Shift+... chord."""
    names = []
    for key in keys:
        for part in [key] if key == "+" else key.split("+"):
            name = part.strip().lower() if part != " " else part
            if not name:
                raise ValueError("Empty key name")
            names.append(_ALIASES.get(name, name))
    if len(names) != len(set(names)):
        raise ValueError("Duplicate key in chord. Use repeat or a separate sequence of presses.")
    return names


def key_sequence(sequence: list[str]) -> list[list[str]]:
    """Each step is one chord. Resolve every key before the first press."""
    if not 1 <= len(sequence) <= 24:
        raise ValueError("sequence needs 1..24 individual keys or chords")
    steps = [
        ["shift", item.lower()] if len(item) == 1 and "A" <= item <= "Z" else normalize_keys([item])
        for item in sequence
    ]
    for chord in steps:
        if chord[-1] in _MODIFIERS or any(k not in _MODIFIERS for k in chord[:-1]):
            raise ValueError("Each step needs one key, optionally prefixed by modifiers")
    return steps


class SequenceInterrupted(InterruptedError):
    def __init__(self, completed: int, total: int):
        super().__init__(f"completed={completed}/{total}. Inspect the next press before resuming.")
        self.completed = completed


def _absolute(value: int, start: int, size: int) -> int:
    # Win32 truncates a normalized absolute input after scaling by the
    # virtual-screen extent. Aim at the pixel's center, including negative origins.
    if not (start <= value < start + size):
        raise ValueError("Point outside the virtual screen")
    return min(65535, ((value - start) * 65536 + 32768) // size)


class _WindowsInput:
    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("Native desktop gestures require Windows")
        from .win_dpi import enable_per_monitor_dpi

        enable_per_monitor_dpi()
        import pyautogui
        import uiautomation as auto
        import win32api
        import win32con
        import win32gui
        import win32process

        self.api, self.con, self.auto = win32api, win32con, auto
        self.gui, self.process = win32gui, win32process
        self.mapping = pyautogui.platformModule.keyboardMapping
        self.fail_safe = pyautogui.failSafeCheck

    def _send(self, event):
        sent = ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event))
        if sent != 1:
            raise RuntimeError("Windows rejected a physical input event")

    def check_point(self, point: Point):
        if not self.api.MonitorFromPoint(point, self.con.MONITOR_DEFAULTTONULL):
            raise ValueError("Gesture path leaves the connected displays")

    def position(self) -> Point:
        return self.api.GetCursorPos()

    def drag_threshold(self) -> Point:
        # Leave the SM_CXDRAG/SM_CYDRAG rectangle before pausing for OLE.
        return tuple(max(6, self.api.GetSystemMetrics(i) + 2) for i in (68, 69))

    def _identity(self, hwnd):
        if not hwnd:
            return None
        root = self.gui.GetAncestor(hwnd, self.con.GA_ROOT)
        return (root, self.process.GetWindowThreadProcessId(root)[1]) if root else None

    def foreground(self):
        return self._identity(self.gui.GetForegroundWindow())

    def window_at(self, point):
        return self._identity(self.gui.WindowFromPoint(point))

    def move(self, point: Point):
        # Pointer-based canvases may drop intermediate SetCursorPos warps.
        # Deliver an actual MOVE event for every sample, without coalescing.
        left, top, width, height = (self.api.GetSystemMetrics(i) for i in range(76, 80))
        x = _absolute(point[0], left, width)
        y = _absolute(point[1], top, height)
        flags = (
            self.con.MOUSEEVENTF_MOVE | self.con.MOUSEEVENTF_ABSOLUTE | 0x4000 | 0x2000
        )  # VIRTUALDESK, MOVE_NOCOALESCE
        self._send(self.auto.MouseInput(x, y, 0, flags))

    def expand_step(self, chord: list[str]) -> list[str]:
        # VkKeyScan maps printable symbols to a base VK plus layout-specific
        # modifiers. Only infer Shift, never manufacture a system shortcut.
        key = chord[-1]
        value = self.mapping.get(key)
        if len(chord) == 1 and len(key) == 1 and key.isprintable() and value and value >> 8 == 1:
            bases = [
                name
                for name, code in self.mapping.items()
                if len(name) == 1 and name.isprintable() and code == value & 0xFF
            ]
            if len(bases) == 1:
                return ["shift", bases[0]]
        return chord

    def check_key(self, key: str):
        vk = self.mapping.get(key)
        if not vk or vk < 0 or vk > 255:
            raise ValueError(f"Unknown or shifted key {key!r}. Use a base key and modifiers.")

    def pressed(self, kind: str, name: str) -> bool:
        vk = self.mapping[name] if kind == "key" else {"left": 1, "middle": 4, "right": 2}[name]
        return bool(self.api.GetAsyncKeyState(vk) & 0x8000)

    def set_pressed(self, kind: str, name: str, down: bool):
        if kind == "key":
            vk = self.mapping[name]
            flags = 0 if down else self.con.KEYEVENTF_KEYUP
            if 0x21 <= vk <= 0x2E or vk in (0x5B, 0x5C, 0x6F, 0x90, 0xA3, 0xA5):
                flags |= self.con.KEYEVENTF_EXTENDEDKEY
            self._send(self.auto.KeyboardInput(vk, self.api.MapVirtualKey(vk, 0), flags))
        else:
            suffix = "DOWN" if down else "UP"
            flags = getattr(self.con, f"MOUSEEVENTF_{name.upper()}{suffix}")
            self._send(self.auto.MouseInput(0, 0, 0, flags))

    def wheel(self, horizontal: bool, ticks: int):
        self._send(self.auto.MouseInput(0, 0, ticks * 120, 0x1000 if horizontal else 0x0800))


def _path(points: list[Point], seconds: float):
    """Smoothstep between waypoints. Visit each corner, including the end."""
    segments = [(a, b, math.dist(a, b)) for a, b in itertools.pairwise(points) if a != b]
    distance = sum(length for _, _, length in segments)
    for (x, y), (ex, ey), length in segments:
        span = seconds * length / distance
        count = max(1, math.ceil(span * 75))
        for frame in range(1, count + 1):
            t = frame / count
            eased = t * t * (3 - 2 * t)
            yield (round(x + (ex - x) * eased), round(y + (ey - y) * eased)), span / count


class Gestures:
    """Serialize native operations. A split drag holds a bounded left-button lease."""

    def __init__(self, backend=None, *, hold_timeout: float = 15):
        if not math.isfinite(hold_timeout) or hold_timeout <= 0:
            raise ValueError("hold_timeout must be positive")
        self._io = backend
        self._timeout = hold_timeout
        self._busy = threading.Lock()
        self._lock = threading.RLock()
        self._pressed: list[tuple[str, str]] = []
        self._expected: Point | None = None
        self._watch: threading.Event | None = None
        self._epoch = 0
        self._cancel_windows = ()

    @property
    def watching(self) -> bool:
        """Read from the low-level user-input hook without taking a dispatch lock."""
        return self._watch is not None

    @property
    def held(self) -> bool:
        with self._lock:
            return ("button", "left") in self._pressed

    def _up(self):
        kind, name = self._pressed[-1]
        try:
            self._io.set_pressed(kind, name, False)
        except (OSError, RuntimeError):
            # Retry the failed release only, never the associated down or
            # motion. A failure after dispatch may already have released it.
            time.sleep(0.01)
            if self._io.pressed(kind, name):
                self._io.set_pressed(kind, name, False)
        self._pressed.pop()

    def release(self):
        """Cancel a gesture and release its inputs. Safe on Esc and server teardown."""
        with self._lock:
            self._epoch += 1
            if self._watch:
                self._watch.set()
                self._watch = None
            self._expected = None
            failures = []
            unresolved = []
            while self._pressed:
                if self._cancel_windows and self._pressed[-1] == ("button", "left"):
                    # QueryContinueDrag interprets a normal release as a drop.
                    # Cross-window modifiers have already been released here.
                    allowed, self._cancel_windows = self._cancel_windows, ()
                    try:
                        self._cancel_ole(allowed)
                    except Exception as exc:  # noqa: BLE001 - still send all outstanding ups
                        failures.append(exc)
                    continue
                try:
                    self._up()
                except Exception as exc:  # noqa: BLE001 - release the remaining inputs too
                    failures.append(exc)
                    unresolved.append(self._pressed.pop())
            if failures:
                # Preserve ownership until a later explicit cleanup succeeds.
                self._pressed.extend(reversed(unresolved))
                raise ExceptionGroup("Some inputs could not be released", failures)

    def _cancel_ole(self, allowed):
        io = self._io
        if not io.pressed("button", "left") or io.foreground() not in allowed:
            return
        if any(io.pressed("key", k) for k in (*_MODIFIERS, "esc")):
            return
        self._pressed.append(("key", "esc"))
        io.set_pressed("key", "esc", True)
        # Give the drag source one message-pump interval before mouse-up.
        time.sleep(0.025)

    def _check(self, epoch):
        if epoch != self._epoch:
            raise InterruptedError("Gesture stopped or hold expired")
        self._io.fail_safe()
        if self._expected is not None and self._io.position() != self._expected:
            raise InterruptedError("Pointer moved externally. Gesture cancelled.")

    def _watchdog(self, guard: Guard):
        event = self._watch = threading.Event()
        expires = time.monotonic() + self._timeout

        def watch():
            while not event.wait(min(0.05, max(0, expires - time.monotonic()))):
                with self._lock:
                    if event is not self._watch:
                        return
                    try:
                        if time.monotonic() >= expires:
                            raise TimeoutError
                        guard()
                        self._check(self._epoch)
                        if not self._io.pressed("button", "left"):
                            raise InterruptedError
                    except Exception:  # noqa: BLE001 - guard errors must end the hold
                        self.release()
                        return

        threading.Thread(target=watch, name="gesture-release", daemon=True).start()

    def run(
        self,
        action: str,
        *,
        points: list[Point] | None = None,
        keys: list[str] | None = None,
        modifiers: list[str] | None = None,
        duration: float = 0,
        repeat: int = 1,
        sequence: list[str] | None = None,
        direction: str = "down",
        amount: int = 1,
        guard: Guard,
        wait: Wait,
        cross_window: bool = False,
        before_drop: Guard | None = None,
        before_press: Guard | None = None,
        check_click: Callable[[Point, int], None] | None = None,
    ) -> str:
        """Perform one gesture. Caller-provided guard and wait must check the stop signal."""
        with self._busy:
            with self._lock:
                if self._pressed and self._watch is None:
                    # A previous release failed. Do not accidentally continue
                    # that gesture or replay an action while cleaning up.
                    self.release()
                    if action == "up" and not points:
                        return "up: pending release completed"
                    raise InterruptedError("Previous input released. Inspect before continuing.")
                epoch = self._epoch
                pending = self.held
                if self._io is None:
                    self._io = _WindowsInput()
            keep = False
            try:
                result = self._perform(
                    epoch,
                    pending,
                    action,
                    [tuple(point) for point in points or []],
                    normalize_keys(keys or []),
                    normalize_keys(modifiers or []),
                    key_sequence(sequence) if sequence is not None else None,
                    duration,
                    repeat,
                    direction,
                    amount,
                    guard,
                    wait,
                    cross_window,
                    before_drop,
                    before_press,
                    check_click,
                )
                with self._lock:
                    if action == "down" or (action == "move" and pending):
                        self._check(epoch)
                        if action == "down":
                            self._watchdog(guard)
                        keep = True
                return result
            finally:
                if not keep:
                    self.release()

    def _perform(
        self,
        epoch,
        pending,
        action,
        points,
        keys,
        mods,
        steps,
        duration,
        repeat,
        direction,
        amount,
        guard,
        wait,
        cross_window,
        before_drop,
        before_press,
        check_click,
    ):
        io = self._io
        if action not in (*_CLICKS, "key", "hold_key", "drag", "down", "up", "move", "scroll"):
            raise ValueError(f"Unknown gesture {action!r}")
        if pending and action not in ("move", "up"):
            raise ValueError("Finish the pending drag before another action")
        if action == "up" and not pending:
            raise ValueError("No pending down. The previous hold may have expired.")
        if not math.isfinite(duration) or not 0 <= duration <= 300:
            raise ValueError("duration must be in 0..300 seconds")
        if type(repeat) is not int or not 1 <= repeat <= 100 or (repeat != 1 and action != "key"):
            raise ValueError("repeat is 1..100 for key only")
        if any(k not in _MODIFIERS for k in mods):
            raise ValueError("Only ctrl, shift, alt, win are modifiers")
        middle_path = action == "middle_click" and len(points) > 1
        if len(points) > 128 or (
            action not in ("drag", "move") and len(points) > 1 and not middle_path
        ):
            raise ValueError("Use a single point, or up to 128 waypoints for drag/move")
        for point in points:
            if len(point) != 2 or any(type(v) is not int for v in point):
                raise ValueError("Expected integer desktop coordinates")
            io.check_point(point)
        if action == "drag" and (len(points) < 2 or len(set(points)) < 2):
            raise ValueError("Drag requires two distinct points")
        if (cross_window or before_drop) and action != "drag":
            raise ValueError("Cross-window drops require a single drag action")
        if action == "move" and not points:
            raise ValueError("move requires a point")
        if action == "scroll" and (
            direction not in _WHEEL or type(amount) is not int or not 1 <= amount <= 100
        ):
            raise ValueError("scroll needs direction up/down/left/right and amount 1..100")
        keyboard = action in ("key", "hold_key")
        if steps:
            if action != "key" or keys or mods or points or repeat != 1 or duration:
                raise ValueError(
                    "Use sequence only with key, without keys, modifiers, repeat or points"
                )
            if hasattr(io, "expand_step"):
                steps = [io.expand_step(chord) for chord in steps]
            for chord in steps:
                for name in chord:
                    io.check_key(name)
        elif keyboard and (not keys or points or set(mods) & set(keys)):
            raise ValueError("Provide one key chord, no points or duplicate modifiers")
        if action == "hold_key" and duration <= 0:
            raise ValueError("hold_key requires a positive duration")
        if not keyboard and keys:
            raise ValueError("Use modifiers, not keys, with pointer actions")
        for name in [*mods, *keys]:
            io.check_key(name)

        # Do not silently adopt a new pointer position if a guard or
        # path preflight took time and the user moved during that check.
        if not pending and (not keyboard or action == "hold_key" or repeat > 1 or steps):
            with self._lock:
                self._expected = io.position()

        # Hover can open a popup without changing the foreground HWND.
        # Preserve the original input window and hit-test again at dispatch.
        origin = None
        if action in (*_CLICKS, "down", "drag") and hasattr(io, "foreground"):
            origin = io.foreground()
            if not origin:
                raise InterruptedError("No active window. Inspect before continuing.")

        def check():
            guard()
            with self._lock:
                self._check(epoch)
                if ("button", "middle") in self._pressed and not io.pressed("button", "middle"):
                    raise InterruptedError("Middle button released externally")
                if self.held and not io.pressed("button", "left"):
                    raise InterruptedError("Left button released externally")

        def pause(seconds):
            # Also check focus during a long hold, even if wait only checks Esc.
            while seconds > 0:
                dt = min(0.04, seconds)
                wait(dt)
                check()
                seconds -= dt

        def down(kind, name):
            nonlocal before_press
            # Every press needs a live check, including successive clicks
            # and the first press after drag endpoint lookups.
            if kind == "button":
                guard()
                if before_press is not None:
                    # Only the first press consumes a prior hover. A click
                    # may itself change the appearance or keyboard focus.
                    before_press()
                    before_press = None
                    guard()
            with self._lock:
                self._check(epoch)
                if io.pressed(kind, name):
                    raise InterruptedError("Input was already pressed. Gesture cancelled.")
                if kind == "button":
                    if origin and (
                        io.foreground() != origin or io.window_at(self._expected) != origin
                    ):
                        raise InterruptedError("Press target changed or became occluded.")
                    # The guard and native queries can themselves take time.
                    self._check(epoch)
                self._pressed.append((kind, name))
                io.set_pressed(kind, name, True)

        def move(point, *, refresh=False):
            with self._lock:
                self._check(epoch)
                if refresh or self._expected != point:
                    io.move(point)
                    self._expected = point
                    self._check(epoch)

        # A diagonal between two valid display pixels can cross a monitor
        # gap. Validate every intended landing before pressing any button.
        if action in ("move", "up"):
            points = [io.position(), *points]
        route = []
        threshold_index = None
        if action in ("drag", "move", "up") or middle_path:
            seconds = duration or (0.32 if pending or action == "drag" or middle_path else 0)
            if action == "drag" and len(points) > 2 and not cross_window and not duration:
                # Bound spacing on long local paths, including long strokes on
                # scaled desktops. An explicit duration still takes precedence.
                distance = sum(math.dist(a, b) for a, b in itertools.pairwise(points))
                seconds = max(seconds, min(distance / 1350, 2.0))
            if cross_window:
                distance = sum(math.dist(a, b) for a, b in itertools.pairwise(points))
                # Long virtual desktops need enough MOVE samples to enter
                # small targets. Keep an explicit slower pace if requested.
                seconds = max(seconds, 0.45, min(distance / 3000, 1.5))
            route = list(_path(points, seconds))
            for point, _ in route:
                io.check_point(point)
            if cross_window:
                sx, sy = points[0]
                dx, dy = io.drag_threshold()
                threshold_index = next(
                    (
                        i
                        for i, ((x, y), _) in enumerate(route)
                        if abs(x - sx) >= dx or abs(y - sy) >= dy
                    ),
                    None,
                )
                if threshold_index is None:
                    raise ValueError("Drag does not exceed the system drag threshold")
        check()
        if pending:
            if mods and set(mods) != {name for kind, name in self._pressed if kind == "key"}:
                raise ValueError("Modifiers must match the original down")
        else:
            if any(io.pressed("button", b) for b in ("left", "right", "middle")):
                raise InterruptedError("A physical mouse button is already held")
            if any(io.pressed("key", k) for k in _MODIFIERS):
                raise InterruptedError("A physical modifier is already held")
            if not cross_window:
                for k in mods:
                    down("key", k)

        if keyboard:
            series = steps or [keys] * repeat
            completed = 0
            try:
                for chord in series:
                    check()
                    for k in chord:
                        down("key", k)
                    if action == "hold_key":
                        pause(duration)
                    with self._lock:
                        self._check(epoch)
                        for _ in chord:
                            self._up()
                    completed += 1
                    if completed < len(series):
                        pause(0.045 if steps else 0.025)
            except Exception as exc:
                if steps:
                    raise SequenceInterrupted(completed, len(steps)) from exc
                raise
            if steps:
                return f"key sequence completed={completed}/{len(steps)}"
            return f"{action} x{repeat}"

        if points and action not in ("move", "up"):
            # A paced approach can already be at the start via SetCursorPos.
            # Deliver a real uncoalesced MOVE before pressing on a canvas.
            move(points[0], refresh=action == "drag" and not cross_window)
            pause(0.09 if cross_window else 0.035)
        if cross_window:
            source, destination = io.foreground(), io.window_at(points[-1])
            if not source or not destination or io.window_at(points[0]) != source:
                raise RuntimeError("Drag endpoints changed. Inspect both windows.")
        if action in ("down", "drag") or middle_path:
            down("button", "middle" if middle_path else "left")
            if action == "down":
                return f"down @ {self._expected}, automatic release in {self._timeout:g}s"
            pause(0.11 if action == "drag" else 0.045)
        if action in ("drag", "move", "up") or middle_path:
            # On re-entry after an app switch the cursor may already be over the
            # target. Deliver a real MOVE even if the path has no displacement.
            if action == "move" and not route and not pending and points:
                check()
                move(points[-1], refresh=True)
            for i, (point, dt) in enumerate(route):
                pause(dt)
                if i == threshold_index:
                    # The OLE loop begins as we leave the drag rectangle.
                    # Stop before crossing if focus or either target changed.
                    if (
                        io.foreground() != source
                        or io.window_at(points[0]) != source
                        or io.window_at(points[-1]) != destination
                    ):
                        raise InterruptedError("Drag endpoints changed before drag threshold.")
                    check()
                    with self._lock:
                        self._check(epoch)
                        self._cancel_windows = (source, destination)
                move(point)
                if i == threshold_index:
                    # The source can now start its OLE loop. Pressing Ctrl
                    # earlier can toggle selection instead of requesting copy.
                    pause(0.12)
                    for k in mods:
                        down("key", k)
                    if mods:
                        pause(0.04)
            if cross_window:
                # Give DragEnter and DragOver time to negotiate a drop effect.
                # Refresh the same pixel so the cursor never overshoots a small target.
                pause(0.15)
                move(points[-1], refresh=True)
                pause(0.18)
                if before_drop is not None:
                    before_drop()
                check()
                with self._lock:
                    self._check(epoch)
                    if io.window_at(points[-1]) != destination:
                        raise RuntimeError("Drop target changed during drag. Inspect before retry.")
                    if any(io.pressed("key", k) != (k in mods) for k in _MODIFIERS):
                        raise InterruptedError("Drop modifiers changed during drag.")
                    # Modifier state selects copy/move at the instant of the drop.
                    self._cancel_windows = ()
                    self._pressed.append(self._pressed.pop(0))
                    self._up()
                # A valid drop often changes foreground immediately. Do not
                # report a false failure or request a replay after mouse-up.
                if mods:
                    time.sleep(0.055)
                return f"drag released @ {points[-1]}. Verify destination before retrying."
            if self.held or middle_path:
                pause(0.045)
            check()
            if before_drop is not None:
                before_drop()
                check()
        elif action in _CLICKS:
            button, count = _CLICKS[action]
            for index in range(count):
                try:
                    if index:
                        pause(0.055)
                    if check_click is not None:
                        check_click(self._expected, index)
                    down("button", button)
                except (RuntimeError, OSError, ValueError) as exc:
                    if check_click is not None and index:
                        raise SequenceInterrupted(index, count) from exc
                    raise
                if action == "middle_click" and duration:
                    pause(duration)
                with self._lock:
                    self._check(epoch)
                    self._up()
        elif action == "scroll":
            horizontal, sign = _WHEEL[direction]
            check()
            with self._lock:
                self._check(epoch)
                io.wheel(horizontal, amount * sign)
        return f"{action} @ {self._expected}"
