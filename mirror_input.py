"""macOS input for one iPhone Mirroring window. No global mouse events."""
import ctypes as ct
import math
import sys
import time

from recording import Point


def _bind(lib, name, result, *args):
    return ct.CFUNCTYPE(result, *args)((name, lib))


def _graphics():
    return ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")


def seconds_idle():
    """Elapsed time only. Do not monitor or record any keyboard events."""
    read = _bind(_graphics(), "CGEventSourceSecondsSinceLastEventType",
                 ct.c_double, ct.c_int, ct.c_uint32)
    return read(1, 0xffffffff)  # HID system state, any input


def window_gesture(pid, info, start, end=None, background=True, cancelled=lambda: False):
    """Send a complete gesture directly to a single process and window.

    The outer frame and the event location are both in logical screen points.
    AppKit also needs the destination window (field 51) for a posted event.
    Confirming a page change is always the caller's responsibility.
    """
    window = info.get("window_id") if info else None
    if not window or not pid or cancelled():
        return False
    x0, y0, width, height = info["outer"]
    for x, y in (start, end or start):
        if not (x0 <= x < x0 + width and y0 + 28 <= y < y0 + height):
            return False

    cg = _graphics()
    ptr, u32 = ct.c_void_p, ct.c_uint32
    create = _bind(cg, "CGEventCreateMouseEvent", ptr, ptr, u32, Point, u32)
    field = _bind(cg, "CGEventSetIntegerValueField", None, ptr, u32, ct.c_int64)
    flags = _bind(cg, "CGEventSetFlags", None, ptr, ct.c_uint64)
    stamp = _bind(cg, "CGEventSetTimestamp", None, ptr, ct.c_uint64)
    post = _bind(cg, "CGEventPostToPid", None, ct.c_int, ptr)
    release = _bind(cg, "CFRelease", None, ptr)
    # Some OS versions also expose a window-local coordinate setter.
    local = (_bind(cg, "CGEventSetWindowLocation", None, ptr, Point)
             if hasattr(cg, "CGEventSetWindowLocation") else None)
    group = time.monotonic_ns() & 0x7fffffff
    sequence = [(5, start, .025), (1, start, .04)]
    if end:
        steps = max(5, min(22, round(math.dist(start, end) / 12)))
        for i in range(1, steps + 1):
            position = tuple(a + (b - a) * i / steps for a, b in zip(start, end))
            sequence.append((6, position, .009))
    sequence.append((2, end or start, 0))
    events = []
    try:
        last = start
        # Allocate the release event before delivering any button-down.
        for kind, (x, y), delay in sequence:
            ev = create(None, kind, Point(x, y), 0)
            if not ev:
                return False
            events.append((ev, kind, delay))
            if local:
                local(ev, Point(x - x0, y - y0))
            if kind == 6:
                field(ev, 4, round(x - last[0]))
                field(ev, 5, round(y - last[1]))
            last = (x, y)
            for key, value in ((51, window), (91, window), (92, window), (40, pid),
                               (0, group), (1, int(kind != 5)), (7, 3)):
                field(ev, key, value)
            # Command-click allows inactive windows to receive a click on macOS.
            flags(ev, (1 << 20) if background else 0)
        pressed = False
        for ev, kind, delay in events:
            if cancelled():
                if pressed:
                    post(pid, events[-1][0])
                return False
            stamp(ev, time.monotonic_ns())
            post(pid, ev)
            pressed = kind in (1, 6)
            if delay:
                time.sleep(delay)
        return True
    finally:
        for event, _, _ in events:
            release(event)


def app_focus(restore=None, expected=None):
    """Read front PID on a fresh AppKit run loop, or restore the previous app."""
    kit = ct.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    ptr = ct.c_void_p
    cls = _bind(kit, "objc_getClass", ptr, ct.c_char_p)
    selector = _bind(kit, "sel_registerName", ptr, ct.c_char_p)
    send = _bind(kit, "objc_msgSend", ptr, ptr, ptr)
    pool = send(cls(b"NSAutoreleasePool"), selector(b"new"))
    try:
        ws = send(cls(b"NSWorkspace"), selector(b"sharedWorkspace"))
        current = send(ws, selector(b"frontmostApplication"))
        pid = _bind(kit, "objc_msgSend", ct.c_int, ptr, ptr)(current, selector(b"processIdentifier"))
        if restore and expected and pid == expected and pid != restore and seconds_idle() >= .6:
            app = _bind(kit, "objc_msgSend", ptr, ptr, ptr, ct.c_int)(
                cls(b"NSRunningApplication"), selector(b"runningApplicationWithProcessIdentifier:"), restore)
            if app:
                _bind(kit, "objc_msgSend", ct.c_bool, ptr, ptr, ct.c_ulong)(
                    app, selector(b"activateWithOptions:"), 2)
        return pid
    finally:
        _bind(kit, "objc_msgSend", None, ptr, ptr)(pool, selector(b"drain"))


if __name__ == "__main__":
    print(app_focus(*(int(arg) for arg in sys.argv[1:])))
