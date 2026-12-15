import logging
import threading
import time
from collections import deque

log = logging.getLogger("mrcplus")


class TimedBuffer:
    """Keeps recent frames with their arrival time, so a delayed one can be picked."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items = deque()
        self.max_age = 0.2

    def push(self, item, t=None):
        now = time.monotonic() if t is None else t
        with self._lock:
            self._items.append((now, item))
            while len(self._items) > 1 and now - self._items[0][0] > self.max_age:
                self._items.popleft()

    def get(self, delay_s=0.0):
        target = time.monotonic() - delay_s
        with self._lock:
            if not self._items:
                return None
            chosen = self._items[0][1]
            for t, item in self._items:
                if t <= target:
                    chosen = item
                else:
                    break
            return chosen

    def latest(self):
        """(time, item) of the newest item, or None."""
        with self._lock:
            return self._items[-1] if self._items else None

    def clear(self):
        with self._lock:
            self._items.clear()


class FpsCounter:
    def __init__(self):
        self.count = 0
        self.start = time.monotonic()
        self.value = 0.0

    def tick(self):
        self.count += 1
        now = time.monotonic()
        if now - self.start >= 1.0:
            self.value = self.count / (now - self.start)
            self.count = 0
            self.start = now


class Receiver(threading.Thread):
    """Base for the Quest and phone receivers: connects, retries, reports status."""

    def __init__(self, name):
        super().__init__(name=name, daemon=True)
        self.buffer = TimedBuffer()
        self.fps = FpsCounter()
        self.status = "Starting..."
        self.connected = False
        self._halt = threading.Event()
        self._sock = None

    def stop(self):
        self._halt.set()
        s = self._sock
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    @property
    def stopped(self):
        return self._halt.is_set()

    def run(self):
        while not self.stopped:
            try:
                self.session()
            except Exception as e:  # noqa: BLE001 - shown to the user, then retried
                if self.stopped:
                    break
                log.info("%s: %s", self.name, e)
                self.status = f"Not connected: {e}"
            finally:
                self.connected = False
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
            self._halt.wait(2.0)
        self.status = "Stopped"

    def session(self):
        raise NotImplementedError
