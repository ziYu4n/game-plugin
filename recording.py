"""Read pointer state only while recording. No screenshots, event taps or keyboard monitoring."""
import ctypes as ct
import math
import threading
import time


class Point(ct.Structure):
    _fields_ = [("x", ct.c_double), ("y", ct.c_double)]


class Rect(ct.Structure):
    _fields_ = [("origin", Point), ("size", Point)]


class MacPointer:
    def __init__(self):
        cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ptr, num = ct.c_void_p, ct.c_uint32

        def bind(lib, name, result, *args):
            return ct.CFUNCTYPE(result, *args)((name, lib))

        self.button = bind(cg, "CGEventSourceButtonState", ct.c_bool, ct.c_int, num)
        self.create = bind(cg, "CGEventCreate", ptr, ptr)
        self.location = bind(cg, "CGEventGetLocation", Point, ptr)
        self.windows = bind(cg, "CGWindowListCopyWindowInfo", ptr, num, num)
        self.bounds = bind(cg, "CGRectMakeWithDictionaryRepresentation", ct.c_bool, ptr, ct.POINTER(Rect))
        self.release = bind(cf, "CFRelease", None, ptr)
        self.count = bind(cf, "CFArrayGetCount", ct.c_long, ptr)
        self.item = bind(cf, "CFArrayGetValueAtIndex", ptr, ptr, ct.c_long)
        self.get = bind(cf, "CFDictionaryGetValue", ptr, ptr, ptr)
        self.number = bind(cf, "CFNumberGetValue", ct.c_bool, ptr, ct.c_int, ptr)
        self.keys = {k: ptr.in_dll(cg, "kCGWindow" + k).value for k in ("Bounds", "OwnerPID", "Layer")}

    def position(self):
        event = self.create(None)
        if not event:
            return None
        try:
            pt = self.location(event)
            return pt.x, pt.y
        finally:
            self.release(event)

    def mirror_at(self, point, pid):
        """Inspect front-to-back geometry. An overlapping browser must not record a tap."""
        windows = self.windows(1 | 16, 0)  # on-screen only, excluding desktop elements
        if not windows:
            return None
        try:
            for index in range(self.count(windows)):
                win = self.item(windows, index)
                rect = Rect()
                bounds = self.get(win, self.keys["Bounds"])
                if not bounds or not self.bounds(bounds, ct.byref(rect)):
                    continue
                x, y, w, h = rect.origin.x, rect.origin.y, rect.size.x, rect.size.y
                if not (x <= point[0] < x + w and y <= point[1] < y + h):
                    continue
                layer, owner = ct.c_int(), ct.c_int()
                for key, dest in (("Layer", layer), ("OwnerPID", owner)):
                    value = self.get(win, self.keys[key])
                    if not value or not self.number(value, 3, ct.byref(dest)):  # kCFNumberSInt32Type
                        return None
                if layer.value != 0:
                    continue
                if owner.value != pid or w < 160 or h < 160 or point[1] < y + 28:
                    return None
                return {"x": x, "y": y, "w": w, "h": h}
        finally:
            self.release(windows)
        return None


def observe(pointer, pid, stop, on_action):
    """Measure intervals at press time. Release outside the original window cancels the step."""
    was_down = pointer.button(0, 0)
    start = None
    while not stop.wait(0.01):
        down = pointer.button(0, 0)
        if down == was_down:
            continue
        was_down = down
        point = pointer.position()
        if down:
            pressed_at = time.monotonic()
            outer = pointer.mirror_at(point, pid) if point else None
            start = point if outer else None
        elif start and point:
            if pointer.mirror_at(point, pid) == outer:
                end = point if math.dist(start, point) >= 9 else None
                on_action(start, outer, pressed_at, end)
            start = None


class Recorder:
    def __init__(self, pid, on_action, on_error):
        pointer = MacPointer()
        self.stop = threading.Event()

        def run():
            try:
                observe(pointer, pid, self.stop, on_action)
            except Exception as exc:
                on_error(str(exc))

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join()
