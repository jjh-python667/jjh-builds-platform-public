"""Local link state and independent provider retry windows."""
import ctypes
import os
from threading import Lock
from time import monotonic


def windows_connected():
    if os.name != "nt":
        return True
    flags = ctypes.c_uint32()
    return bool(ctypes.windll.wininet.InternetGetConnectedState(ctypes.byref(flags), 0))


class Connectivity:
    def __init__(self, check=windows_connected, clock=monotonic):
        self.check, self.clock = check, clock
        self.lock = Lock()
        self.online = None
        self.retry = {}

    def connected(self):
        try:
            online = bool(self.check())
        except OSError:
            online = False
        with self.lock:
            if online and self.online is False:
                self.retry.clear()
            self.online = online
        return online

    def allows(self, channel):
        if not self.connected():
            return False
        with self.lock:
            return self.clock() >= self.retry.get(channel, (0, 0))[0]

    def failed(self, channel):
        with self.lock:
            attempt = min(5, self.retry.get(channel, (0, 0))[1] + 1)
            self.retry[channel] = (self.clock() + min(120, 4 * 2 ** attempt), attempt)

    def succeeded(self, channel):
        with self.lock:
            self.retry.pop(channel, None)
