"""Windows MIDI Input through WinMM."""
import ctypes
import queue
import sys
import threading

IS_WIN = sys.platform == "win32"
if IS_WIN:
    from ctypes import wintypes
    _w = ctypes.WinDLL("winmm")
    CALLBACK_FUNCTION = 0x00030000
    MIM_DATA = 0x3C3

    class _Caps(ctypes.Structure):
        _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD),
                    ("vDriverVersion", wintypes.UINT), ("szPname", ctypes.c_wchar * 32),
                    ("dwSupport", wintypes.DWORD)]

    _CALLBACK = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t)
    _w.midiInGetNumDevs.restype = wintypes.UINT
    _w.midiInGetDevCapsW.argtypes = [wintypes.UINT, ctypes.POINTER(_Caps), wintypes.UINT]
    _w.midiInGetDevCapsW.restype = wintypes.UINT
    _w.midiInOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.UINT, _CALLBACK, ctypes.c_size_t, wintypes.DWORD]
    _w.midiInOpen.restype = wintypes.UINT
    for _fn in ("midiInStart", "midiInStop", "midiInReset", "midiInClose"):
        getattr(_w, _fn).argtypes = [ctypes.c_void_p]
        getattr(_w, _fn).restype = wintypes.UINT


class MidiInput:
    def __init__(self, on_message):
        self.on_message, self.handle, self.want, self.port, self.error = on_message, None, "", "", ""
        self._callback, self._q = None, queue.Queue()
        self._lock = threading.RLock()
        threading.Thread(target=self._dispatch, daemon=True, name="midi-input").start()

    @staticmethod
    def ports():
        if not IS_WIN:
            return []
        out = []
        for i in range(_w.midiInGetNumDevs()):
            caps = _Caps()
            if _w.midiInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                out.append(caps.szPname)
        return out

    def _dispatch(self):
        while True:
            status, d1, d2 = self._q.get()
            try:
                self.on_message(status, d1, d2)
            except Exception:
                pass

    def _close(self):
        with self._lock:
            if self.handle:
                handle = self.handle
                self.handle = None
                _w.midiInStop(handle)
                _w.midiInReset(handle)
                _w.midiInClose(handle)
                self.port = ""
                self._callback = None

    def open(self, name):
        with self._lock:
            if IS_WIN:
                self._close()
            self.want, self.error = name or "", ""
            if not name:
                return
            if not IS_WIN:
                self.error = "MIDI-вход работает только в Windows"
                return
            names = self.ports()
            if name not in names:
                self.error = f"MIDI-вход «{name}» не найден"
                return

            def callback(_h, msg, _i, packed, _t):
                if msg == MIM_DATA:
                    packed = int(packed)
                    self._q.put((packed & 255, (packed >> 8) & 127, (packed >> 16) & 127))

            self._callback = _CALLBACK(callback)
            h = ctypes.c_void_p()
            result = _w.midiInOpen(ctypes.byref(h), names.index(name), self._callback, 0, CALLBACK_FUNCTION)
            if result:
                self._callback = None
                self.error = f"MIDI-вход «{name}» не открылся: код {result}"
                return
            self.handle, self.port = h, name
            result = _w.midiInStart(self.handle)
            if result:
                self.error = f"MIDI-вход «{name}» не запустился: код {result}"
                self._close()

    def close(self):
        with self._lock:
            if IS_WIN:
                self._close()
            self.want = ""

    def configure(self, name):
        with self._lock:
            if name != self.want or (name and not self.handle):
                self.open(name)

    def status(self):
        with self._lock:
            return {"port": self.want, "open": bool(self.handle), "error": self.error}
