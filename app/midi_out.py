"""MIDI-выходы для Windows через winmm (ctypes): без внешних библиотек, в .exe ничего докладывать не нужно.

MidiOut: один порт Windows. MidiHub: именованные выходы из настроек (имя -> порт); кью ссылаются на выход по имени.

Sunlite Suite 2 принимает MIDI от устройств Windows. Порт, в который пишет Show Control, должен быть виртуальным
(например loopMIDI): в нём создаётся порт, мы выбираем его как выход, а в Sunlite Suite 2 тот же порт включается как вход.
Один и тот же порт двумя программами сразу открыть нельзя, поэтому нужен именно виртуальный кабель.
"""
import sys
import threading
import time

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    class _Caps(ctypes.Structure):
        _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD), ("vDriverVersion", wintypes.UINT),
                    ("szPname", ctypes.c_wchar * 32), ("wTechnology", wintypes.WORD), ("wVoices", wintypes.WORD),
                    ("wNotes", wintypes.WORD), ("wChannelMask", wintypes.WORD), ("dwSupport", wintypes.DWORD)]

    _w = ctypes.windll.winmm
    _w.midiOutGetNumDevs.restype = wintypes.UINT
    _w.midiOutGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(_Caps), wintypes.UINT]
    _w.midiOutGetDevCapsW.restype = wintypes.UINT
    _w.midiOutOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    _w.midiOutOpen.restype = wintypes.UINT
    _w.midiOutShortMsg.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _w.midiOutShortMsg.restype = wintypes.UINT
    _w.midiOutReset.argtypes = [ctypes.c_void_p]
    _w.midiOutClose.argtypes = [ctypes.c_void_p]
    _w.midiOutGetErrorTextW.argtypes = [wintypes.UINT, ctypes.c_wchar_p, wintypes.UINT]

    class _Hdr(ctypes.Structure):                      # MIDIHDR для длинных сообщений (SysEx)
        _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD), ("dwBytesRecorded", wintypes.DWORD),
                    ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD), ("lpNext", ctypes.c_void_p),
                    ("reserved", ctypes.c_size_t), ("dwOffset", wintypes.DWORD), ("dwReserved", ctypes.c_size_t * 8)]

    for _f in (_w.midiOutPrepareHeader, _w.midiOutLongMsg, _w.midiOutUnprepareHeader):
        _f.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Hdr), wintypes.UINT]
        _f.restype = wintypes.UINT


def _err(code):
    buf = ctypes.create_unicode_buffer(256)
    _w.midiOutGetErrorTextW(code, buf, 256)
    return buf.value or f"код {code}"


class MidiOut:
    def __init__(self):
        self.lock = threading.Lock()
        self.handle = None
        self.port = ""          # имя открытого порта
        self.want = ""          # какой порт выбран (если не открылся, пробуем снова при отправке)
        self.error = ""

    @staticmethod
    def ports():
        if not IS_WIN:
            return []
        out = []
        for i in range(_w.midiOutGetNumDevs()):
            caps = _Caps()
            if _w.midiOutGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                out.append(caps.szPname)
        return out

    def _close(self):
        if self.handle:
            _w.midiOutReset(self.handle)
            _w.midiOutClose(self.handle)
        self.handle, self.port = None, ""

    def open(self, name):
        """Открыть порт по имени (пустое имя = закрыть). При неудаче бросает исключение; выбор запоминается."""
        with self.lock:
            self.want = name or ""
            self._close()
            self.error = ""
            if not name:
                return
            if not IS_WIN:
                self.error = "MIDI работает только в Windows"
                raise RuntimeError(self.error)
            names = self.ports()
            if name not in names:
                self.error = f"MIDI-порт «{name}» не найден (запущен ли loopMIDI?)"
                raise RuntimeError(self.error)
            h = ctypes.c_void_p()
            r = _w.midiOutOpen(ctypes.byref(h), names.index(name), 0, 0, 0)
            if r:
                self.error = f"MIDI-порт «{name}» не открылся: {_err(r)}"
                raise RuntimeError(self.error)
            self.handle, self.port = h, name

    def send(self, status, d1=0, d2=0):
        with self.lock:
            need_open = self.handle is None and self.want
        if need_open:
            self.open(self.want)         # порт мог появиться позже запуска программы
        with self.lock:
            if self.handle is None:
                raise RuntimeError("MIDI-порт не выбран")
            r = _w.midiOutShortMsg(self.handle, (status & 0xFF) | ((d1 & 0x7F) << 8) | ((d2 & 0x7F) << 16))
            if r:
                self._close()            # порт пропал (закрыли loopMIDI): в следующий раз откроем заново
                raise RuntimeError(f"MIDI: {_err(r)}")

    def send_sysex(self, data):
        with self.lock:
            need_open = self.handle is None and self.want
        if need_open:
            self.open(self.want)
        with self.lock:
            if self.handle is None:
                raise RuntimeError("MIDI-порт не выбран")
            buf = ctypes.create_string_buffer(bytes(data), len(data))
            hdr = _Hdr(lpData=ctypes.cast(buf, ctypes.c_void_p), dwBufferLength=len(data), dwBytesRecorded=len(data))
            size = ctypes.sizeof(hdr)
            r = _w.midiOutPrepareHeader(self.handle, ctypes.byref(hdr), size)
            if not r:
                r = _w.midiOutLongMsg(self.handle, ctypes.byref(hdr), size)
                for _ in range(100):                                  # ждём, пока драйвер заберёт буфер (MHDR_DONE)
                    if r or hdr.dwFlags & 1:
                        break
                    time.sleep(0.001)
                if not r and not hdr.dwFlags & 1:
                    _w.midiOutReset(self.handle)                      # иначе буфер освободится под драйвером
                _w.midiOutUnprepareHeader(self.handle, ctypes.byref(hdr), size)
            if r:
                self._close()
                raise RuntimeError(f"MIDI: {_err(r)}")

    def close(self):
        with self.lock:
            self.want = ""
            self._close()


class MidiHub:
    """Именованные выходы: [{"name": "Свет", "port": "loopMIDI Port", "presets": [{"name": "Blackout", "msg": "note", ...}]}].
    Кью шлёт сообщение в выход по имени: вручную или по имени пресета этого выхода."""

    def __init__(self):
        self.outs = {}                    # имя -> MidiOut
        self.presets = {}                 # имя выхода -> {имя пресета: сообщение}

    @staticmethod
    def ports():
        return MidiOut.ports()

    def names(self):
        return list(self.outs)

    @staticmethod
    def fresh_ports():
        """Список портов «с нуля». winmm запоминает порты при старте программы, поэтому новый порт (включили loopMIDI,
        подключили контроллер) в работающем процессе не виден. Спрашиваем у свежего процесса; None, если не вышло."""
        import json
        import subprocess
        import sys
        import os
        if not IS_WIN:
            return None
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cmd = [sys.executable, "--list-midi"] if getattr(sys, "frozen", False) else [sys.executable, os.path.join(here, "server.py"), "--list-midi"]
        env = {k: v for k, v in os.environ.items() if k != "_MEIPASS2" and not k.startswith("_PYI_")}
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=40, env=env, cwd=os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else here,
                               creationflags=0x08000000)               # CREATE_NO_WINDOW
            return json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except Exception:
            return None

    def configure(self, outs):
        """Привести открытые порты и пресеты к настройкам. Порт, который не открылся, не ошибка: пробуем снова при отправке."""
        keep = {o["name"] for o in outs}
        for name in [n for n in self.outs if n not in keep]:      # сначала закрываем лишние: порт мог просто сменить имя выхода
            self.outs.pop(name).close()
        for o in outs:
            p = self.outs.get(o["name"])
            if p is None:
                p = self.outs[o["name"]] = MidiOut()
            if p.want != o["port"] or p.handle is None:
                try:
                    p.open(o["port"])
                except Exception:
                    pass                                         # причина лежит в p.error и видна в настройках
        self.presets = {o["name"]: {q["name"]: dict(q) for q in o.get("presets", [])} for o in outs}

    def status(self):
        return [{"name": n, "port": p.want, "open": p.handle is not None, "error": p.error} for n, p in self.outs.items()]

    def preset_lists(self):
        return {n: list(v.values()) for n, v in self.presets.items()}

    def _pick(self, out):
        if not out:                                              # кью без выбранного выхода: годится, если выход всего один
            if len(self.outs) != 1:
                raise RuntimeError("не выбран MIDI-выход")
            return next(iter(self.outs))
        if out not in self.outs:
            raise RuntimeError(f"MIDI-выход «{out}» не настроен (Настройки → MIDI)")
        return out

    def preset(self, out, name):
        out = self._pick(out)
        sp = self.presets.get(out, {}).get(name)
        if sp is None:
            raise RuntimeError(f"у выхода «{out}» нет пресета «{name}» (Настройки → MIDI)")
        return sp

    def send(self, out, status, d1=0, d2=0):
        out = self._pick(out)
        p = self.outs[out]
        if not p.want:
            raise RuntimeError(f"у MIDI-выхода «{out}» не выбран порт (Настройки → MIDI)")
        p.send(status, d1, d2)

    def raw(self, out, data):
        """Готовые байты: короткое сообщение (до 3 байт) или SysEx."""
        if data[0] != 0xF0:
            return self.send(out, *data)
        out = self._pick(out)
        if not self.outs[out].want:
            raise RuntimeError(f"у MIDI-выхода «{out}» не выбран порт (Настройки → MIDI)")
        self.outs[out].send_sysex(data)

    def play(self, out, spec, on_error=None):
        """Отправить сообщение, описанное полями msg / channel / note / value / hold (кью или пресет)."""
        clamp = lambda v, lo, hi: max(lo, min(hi, int(float(v or 0))))
        ch = clamp(spec.get("channel", 1), 1, 16) - 1
        num, val, kind = clamp(spec.get("note"), 0, 127), clamp(spec.get("value"), 0, 127), spec.get("msg", "note")
        out = self._pick(out)
        send = lambda *a: self.send(out, *a)
        if kind == "cc":
            send(0xB0 | ch, num, val)
        elif kind == "pc":
            send(0xC0 | ch, num, 0)
        elif kind == "note_off":
            send(0x80 | ch, num, 0)
        else:
            send(0x90 | ch, num, max(val, 1))                    # velocity 0 у note-on значит «выключить»
            if kind == "note":
                def off():
                    try:
                        send(0x80 | ch, num, 0)
                    except Exception as e:
                        if on_error:
                            on_error(e)
                t = threading.Timer(max(float(spec.get("hold") or 0), 0.0), off)
                t.daemon = True
                t.start()

    def close(self):
        for p in self.outs.values():
            p.close()
        self.outs = {}
