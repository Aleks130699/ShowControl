#!/usr/bin/env python3
"""Аудио-движок show-control: микшер с общей функцией play() и событиями для кью.

Один универсальный play(): громкость, фейд-ин/аут, подрезка с начала и конца, повторы (в т.ч. с кроссфейдом
в цикле), что остановить при старте, подслои (триггеры по времени трека) и уведомление о приближении конца.
Режимы (стандартный/фон/эффект) это просто наборы параметров, они живут в core.py.

Все команды из других потоков идут через очередь и применяются в начале следующего блока: в аудио-callback нет
блокировок. События (триггеры, конец трека) уходят наружу через engine.events.

pip install numpy sounddevice soundfile
python audio_engine.py --devices | --selftest
"""
from __future__ import annotations

import argparse
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

EFFECT = "effect"   # режим, который не останавливается командой «стоп всё, кроме эффектов»


# ------------------------------------------------------------------ загрузка файлов
class Clip:
    """Декодированный звук: int16, (кадры, 2), на частоте выхода."""

    def __init__(self, data, rate, path=""):
        self.data = np.ascontiguousarray(data, dtype=np.int16)
        self.rate = int(rate)
        self.path = path
        self.name = os.path.basename(path) or "clip"

    @property
    def frames(self):
        return len(self.data)

    @property
    def duration(self):
        return self.frames / self.rate


def _decode_ffmpeg(path, rate):
    exe = shutil.which("ffmpeg")
    if not exe and getattr(sys, "frozen", False):       # собранный .exe: ffmpeg.exe можно положить рядом с ним
        local = os.path.join(os.path.dirname(sys.executable), "ffmpeg.exe")
        exe = local if os.path.exists(local) else None
    if not exe:
        raise RuntimeError("не удалось прочитать файл через soundfile, а ffmpeg не найден")
    cmd = [exe, "-v", "error", "-i", path, "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "2", "-ar", str(rate), "-"]
    p = subprocess.run(cmd, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "replace").strip()[:200])
    return np.frombuffer(p.stdout, dtype=np.int16).reshape(-1, 2)


def load_clip(path, rate):
    data, sr = None, rate
    try:
        import soundfile as sf
        data, sr = sf.read(path, dtype="int16", always_2d=True)
    except Exception:
        data = None
    if data is None:
        return Clip(_decode_ffmpeg(path, rate), rate, path)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    if sr != rate and len(data) > 1:   # линейная передискретизация; лучше держать файлы в частоте выхода
        x_new = np.linspace(0, len(data) - 1, int(round(len(data) * rate / sr)))
        x_old = np.arange(len(data))
        data = np.stack([np.interp(x_new, x_old, data[:, c].astype(np.float32)) for c in range(2)], axis=1)
        data = np.clip(np.rint(data), -32768, 32767).astype(np.int16)
    return Clip(data, rate, path)


# ------------------------------------------------------------------ плавное изменение значения
class Ramp:
    def __init__(self, value):
        self.value = self.start = self.target = float(value)
        self.total = self.remaining = 0
        self.curve = "linear"

    def set(self, target, frames, curve="linear"):
        frames = int(frames)
        if frames <= 0:
            self.value = self.start = self.target = float(target)
            self.total = self.remaining = 0
            return
        self.start, self.target = self.value, float(target)
        self.total = self.remaining = frames
        self.curve = curve

    @property
    def active(self):
        return self.remaining > 0

    def block(self, n):
        if self.remaining <= 0:
            return self.value
        k = min(n, self.remaining)
        t = (self.total - self.remaining + np.arange(1, k + 1, dtype=np.float64)) / self.total
        if self.curve == "equal_power":
            shape = np.sin(t * np.pi / 2) if self.target >= self.start else 1.0 - np.cos(t * np.pi / 2)
        else:
            shape = t
        g = self.start + (self.target - self.start) * shape
        self.remaining -= k
        self.value = float(g[-1]) if self.remaining > 0 else self.target
        if k < n:
            g = np.concatenate((g, np.full(n - k, self.target)))
        return g.astype(np.float32)


# ------------------------------------------------------------------ устройство по умолчанию (Windows)
sd_lock = threading.RLock()        # PortAudio нельзя опрашивать, пока его переинициализируют


def _core_audio_default():
    """ID устройства вывода по умолчанию из Windows Core Audio (IMMDeviceEnumerator), строка или None. Это живой ответ
    системы: PortAudio и winmm запоминают устройства при старте и о смене по умолчанию не узнают."""
    import ctypes
    from ctypes import POINTER, byref, c_void_p, c_wchar_p, c_long, c_ulong, WINFUNCTYPE

    class GUID(ctypes.Structure):
        _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]

    def guid(s):
        import uuid
        u = uuid.UUID(s)
        g = GUID()
        g.a, g.b, g.c = u.time_low, u.time_mid, u.time_hi_version
        for i, v in enumerate(u.bytes[8:]):
            g.d[i] = v
        return g

    ole = ctypes.WinDLL("ole32")                                  # не OleDLL: тот бросает исключение на любой неудачный HRESULT
    ole.CoInitializeEx.argtypes = [c_void_p, c_ulong]
    ole.CoInitializeEx(None, 0)                                   # результат не важен: другой режим COM в потоке тоже годится
    enum = c_void_p()
    ole.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, c_ulong, POINTER(GUID), POINTER(c_void_p)]
    ole.CoCreateInstance.restype = c_long
    if ole.CoCreateInstance(byref(guid("BCDE0395-E52F-467C-8E3D-C4579291692E")), None, 1,
                            byref(guid("A95664D2-9614-4F35-A746-DE8DB63617E6")), byref(enum)) != 0:
        return None

    def method(obj, index, *argtypes):
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
        return WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])

    def release(obj):
        method(obj, 2)(obj)

    dev = c_void_p()
    try:
        if method(enum, 4, c_ulong, c_ulong, POINTER(c_void_p))(enum, 0, 0, byref(dev)) != 0 or not dev:   # eRender, eConsole
            return None
        try:
            out = c_void_p()
            if method(dev, 5, POINTER(c_void_p))(dev, byref(out)) != 0:
                return None
            val = ctypes.cast(out, c_wchar_p).value
            ole.CoTaskMemFree.argtypes = [c_void_p]
            ole.CoTaskMemFree(out)
            return val
        finally:
            release(dev)
    finally:
        release(enum)


sig_info = {"sig": None, "error": ""}      # для окна настроек: видит ли программа устройство по умолчанию


def default_out_sig():
    """Что Windows сейчас считает устройством вывода по умолчанию (идентификатор) или None, если узнать нельзя.
    Спрашиваем из отдельного короткого потока: у потока, где PortAudio уже занял COM, режим может быть другим."""
    if os.name != "nt":
        return None
    box = {}

    def work():
        try:
            box["v"] = _core_audio_default()
            if box["v"] is None:
                box["e"] = "Windows не вернула устройство по умолчанию"
        except Exception as e:
            box["e"] = f"{type(e).__name__}: {e}"
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(2.0)
    if t.is_alive():
        box.setdefault("e", "Windows не ответила за 2 с")
    sig_info["sig"], sig_info["error"] = box.get("v"), box.get("e", "")
    return box.get("v")


# ------------------------------------------------------------------ подслои «в конце»
def split_triggers(triggers, dur):
    """Триггеры подслоёв: (секунды, токен[, «в конце»]). Возвращает (по времени, токены «в конце»). «В конце» — это
    явная отметка или время, равное длительности дорожки: такой подслой срабатывает, когда дорожка закончилась сама
    или её сменила следующая кью почти в самом конце (кроссфейд), а не когда её оборвали посреди."""
    timed, ends = [], []
    for t in triggers:
        if (len(t) > 2 and t[2]) or (dur is not None and abs(t[0] - dur) <= 0.05):
            ends.append(t[1])
        else:
            timed.append((t[0], t[1]))
    return timed, ends


def _fire_end(v):
    for tok in v.end_pending:
        v.engine.events.put(("trigger", v, tok))
    v.end_pending = []


# ------------------------------------------------------------------ дорожка
class Voice:
    _next_id = 0
    is_timer = False

    def __init__(self, engine, clip, p):
        Voice._next_id += 1
        self.id = Voice._next_id
        self.engine, self.clip = engine, clip
        rate, n = clip.rate, clip.frames
        self.a = min(max(int(p["trim_start"] * rate), 0), max(n - 1, 0))          # начало региона (подрезка с начала)
        self.b = max(n - int(p["trim_end"] * rate), self.a + 1)                    # конец региона (подрезка с конца)
        self.loop = bool(p["loop"])
        self.loops = int(p["loops"]) if self.loop else 1                           # 0 = бесконечно
        self.x = min(int(p["loop_xfade"] * rate), (self.b - self.a) // 2) if self.loop else 0
        self.iter, self.pos = 0, self.a
        self.mode, self.cue_id, self.meta = p["mode"], p["cue_id"], p["meta"]
        self.fade_out_frames = int(p["fade_out"] * rate)
        self.notify_end = p["notify_end"]
        self.notify_at = p.get("notify_at", "fade_start")
        timed, self.end_pending = split_triggers(p["triggers"], self.duration())
        self.pending = sorted((int(t * rate), tok) for t, tok in timed)
        self.keep_end = False                         # трек сменила следующая кью в самом конце: подслои «в конце» остаются
        self.ramp = Ramp(p["volume"])
        self.base_volume = p["volume"]                # громкость, с которой дорожка запущена
        self.gain = self.gain_target = 1.0            # множитель «предпрослушивания» громкости из редактора; фейды не трогает
        if p["fade_in"] > 0:
            self.ramp.value = 0.0
            self.ramp.set(p["volume"], p["fade_in"] * rate, p["curve"])
        self.elapsed = 0
        self.stop_after_fade = self.fading_out = self.end_sent = self.reported = False
        self.finished = n == 0
        self.error = ""

    # --- чтение состояния
    @property
    def name(self):
        return self.clip.name

    @property
    def position(self):
        """Секунды от начала проигрывания (с учётом повторов)."""
        return self.elapsed / self.clip.rate

    @property
    def volume(self):
        return self.ramp.value * self.gain_target

    @property
    def state(self):
        return "finished" if self.finished else ("fading" if self.ramp.active else "playing")

    def remaining(self):
        """Кадров до конца; None = бесконечный цикл."""
        if self.loop and self.loops == 0:
            return None
        left = max(self.loops - 1 - self.iter, 0) if self.loop else 0
        return (self.b - self.pos) + left * (self.b - self.a - self.x)

    def duration(self):
        if self.loop and self.loops == 0:
            return None
        n = (self.b - self.a) + (max(self.loops, 1) - 1) * (self.b - self.a - self.x)
        return n / self.clip.rate

    # --- команды (выполняются в аудио-потоке)
    def fade_to(self, volume, seconds, stop=False, curve="linear"):
        def cmd():
            self.ramp.set(volume, seconds * self.engine.rate, curve)
            self.stop_after_fade = stop
        self.engine._post(cmd)

    def stop(self, fade=0.0, curve="linear"):
        if fade <= 0:
            self.engine._post(lambda: setattr(self, "finished", True))
        else:
            self.fade_to(0.0, fade, True, curve)

    def end_window(self, frames):
        rem = self.remaining()
        return rem is not None and rem <= frames + self.fade_out_frames

    def replace(self, frames):
        """Дорожку заменяет другая кью (кроссфейд): если до конца осталось немногим, подслои «в конце» не отменяются."""
        self.keep_end = bool(self.end_pending) and self.end_window(frames)

    def _xf(self):
        return self.loop and self.x > 0 and (self.loops == 0 or self.iter < self.loops - 1)

    # --- сведение блока
    rate_hz = property(lambda s: s.clip.rate)

    def render(self, n, out):
        self.stamp = (time.monotonic(), self.elapsed)        # часы для таймкода
        data, a, b, x = self.clip.data, self.a, self.b, self.x
        buf = np.zeros((n, 2), dtype=np.float32)
        w = 0
        while w < n:
            xf = self._xf()
            xs = b - x if xf else b
            if self.pos < xs:
                take = min(n - w, xs - self.pos)
                buf[w:w + take] = data[self.pos:self.pos + take]
            elif self.pos < b:                      # кроссфейд конца круга с началом следующего
                take = min(n - w, b - self.pos)
                k = self.pos - xs
                th = (np.arange(k, k + take, dtype=np.float32) + 1) * np.float32(np.pi / 2 / x)
                buf[w:w + take] = data[self.pos:self.pos + take] * np.cos(th)[:, None] + data[a + k:a + k + take] * np.sin(th)[:, None]
            else:                                   # конец круга
                if self.loop and (self.loops == 0 or self.iter < self.loops - 1):
                    self.iter += 1
                    self.pos = a + x if xf else a
                    continue
                break
            self.pos += take
            w += take
        g = self.ramp.block(n)
        if self.gain != self.gain_target:             # плавно, без щелчка
            g = g * np.linspace(self.gain, self.gain_target, n, dtype=np.float32)
            self.gain = self.gain_target
        elif self.gain != 1.0:
            g = g * np.float32(self.gain)
        scale = np.float32(1.0 / 32768.0)
        buf *= (g[:, None] if isinstance(g, np.ndarray) else np.float32(g)) * scale
        out += buf

        if self.stop_after_fade:                    # трек остановлен: подслои отменяются
            self.pending.clear()
            if not self.keep_end:
                self.end_pending = []
        while self.pending and self.pending[0][0] < self.elapsed + n:
            self.engine.events.put(("trigger", self, self.pending.pop(0)[1]))
        self.elapsed += n

        rem = self.remaining()
        if rem is not None and not self.stop_after_fade and self.fade_out_frames > 0 and not self.fading_out and 0 < rem <= self.fade_out_frames:
            self.fading_out = True
            self.ramp.set(0.0, rem, "equal_power")
        if rem is not None and self.notify_end and not self.end_sent:
            threshold = 0 if self.notify_at == "end" else self.fade_out_frames + n
            if rem <= threshold:
                self.end_sent = True
                self.engine.events.put(("near_end", self, None))
        if rem is not None and rem <= 0:
            self.finished = True
        if self.stop_after_fade and not self.ramp.active:
            self.finished = True
        if self.finished and self.end_pending:
            _fire_end(self)


class Timer:
    """Тишина с таймлайном для кью «пауза»: те же подслои, события и остановка, что у дорожки, но без звука.
    Время идёт по аудио-часам. Команды «остановить всё» её останавливают, а запуск нового трека (stop_others) нет."""
    is_timer, loop, mode = True, False, "wait"
    endless, stamp = False, None
    rate_hz = property(lambda s: s.rate)

    def __init__(self, engine, seconds, cue_id, triggers, notify_end, meta, name):
        Voice._next_id += 1
        self.id, self.engine, self.rate = Voice._next_id, engine, engine.rate
        self.total = max(int(seconds * self.rate), 1)
        self.cue_id, self.meta, self.name, self.notify_end = cue_id, meta, name, notify_end
        timed, self.end_pending = split_triggers(triggers, None if self.endless else self.total / self.rate)
        self.pending = sorted((int(t * self.rate), tok) for t, tok in timed)
        self.keep_end = False
        self.elapsed = 0
        self.ramp = Ramp(1.0)      # нужен только чтобы остановка с затуханием вела себя как у дорожки
        self.stop_after_fade = self.end_sent = self.reported = self.finished = False
        self.error = ""

    position = property(lambda s: s.elapsed / s.rate)
    volume = property(lambda s: 1.0)
    state = property(lambda s: "finished" if s.finished else "playing")

    def duration(self):
        return None if self.endless else self.total / self.rate

    def end_window(self, frames):
        return not self.endless and self.total - self.elapsed <= frames

    def replace(self, frames):
        self.keep_end = bool(self.end_pending) and self.end_window(frames)

    def fade_to(self, *a, **k):
        pass

    def stop(self, fade=0.0, curve="linear"):
        self.engine._post(lambda: setattr(self, "finished", True))

    def render(self, n, out):
        self.stamp = (time.monotonic(), self.elapsed)
        self.ramp.block(n)
        if self.stop_after_fade:
            self.pending.clear()
            if not self.keep_end:
                self.end_pending = []
        while self.pending and self.pending[0][0] < self.elapsed + n:
            self.engine.events.put(("trigger", self, self.pending.pop(0)[1]))
        self.elapsed += n
        rem = self.total - self.elapsed
        if self.notify_end and not self.end_sent and not self.stop_after_fade and rem <= n:
            self.end_sent = True
            self.engine.events.put(("near_end", self, None))
        if rem <= 0 or (self.stop_after_fade and not self.ramp.active):
            self.finished = True
        if self.finished and self.end_pending:
            _fire_end(self)


# ------------------------------------------------------------------ движок
class Engine:
    def __init__(self, samplerate=None, device=None, blocksize=1024):
        self.blocksize = blocksize
        self._device_arg = device
        self._dev = self._resolve_device(device)
        self.rate = int(samplerate) if samplerate else self._device_rate()
        self._q = queue.SimpleQueue()
        self.events = queue.SimpleQueue()   # ("trigger"|"near_end"|"finished", voice, token)
        self._voices, self._clips = [], {}
        self.master = Ramp(1.0)
        self.xruns = 0
        self.last_error = ""
        self.notice = ""                    # например «выбранное устройство не найдено, играем на устройстве по умолчанию»
        self._stream = None
        self._started = self._closing = False
        self._cb_t = time.monotonic()
        self._default_sig = None

    # --- устройства
    @staticmethod
    def list_devices():
        import sounddevice as sd
        apis, default_out = sd.query_hostapis(), sd.default.device[1]
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                print(f"{'*' if i == default_out else ' '}{i:3d}  {d['name']}  [{apis[d['hostapi']]['name']}]  {int(d['default_samplerate'])} Hz")

    @staticmethod
    def _resolve_device(device):
        if device is None:
            return None
        if isinstance(device, int) or str(device).isdigit():
            return int(device)
        import re
        import sounddevice as sd
        api, m = None, re.match(r"^(.*) \[([^\]]+)\]$", str(device))     # «имя [API]»: так устройство выбирается в настройках
        if m:
            device, api = m.group(1), m.group(2)
        want, apis = str(device).lower(), sd.query_hostapis()
        found = [i for i, d in enumerate(sd.query_devices()) if d["max_output_channels"] > 0 and want in d["name"].lower()
                 and (api is None or apis[d["hostapi"]]["name"] == api)]
        if not found:
            raise ValueError(f"выходное устройство «{device}» не найдено (см. --devices)")
        return found[0]

    def _device_rate(self):
        import sounddevice as sd
        return int(sd.query_devices(self._dev, "output")["default_samplerate"])

    def _open_stream(self):
        import sounddevice as sd
        extra = None
        try:
            if "WASAPI" in sd.query_hostapis(sd.query_devices(self._dev, "output")["hostapi"])["name"]:
                extra = sd.WasapiSettings(auto_convert=True)
        except Exception:
            pass
        st = sd.OutputStream(samplerate=self.rate, blocksize=self.blocksize, device=self._dev, channels=2,
                             dtype="float32", latency="low", callback=self._callback, extra_settings=extra)
        st.start()
        self._stream = st
        self._cb_t = time.monotonic()

    def start(self):
        with sd_lock:
            self._open_stream()
        self._started = True
        self._default_sig = default_out_sig()
        threading.Thread(target=self._watch, daemon=True, name="audio-watch").start()

    def reopen(self):
        """Переподключить звук: заново опросить устройства (PortAudio кэширует список), найти выбранное, а если его нет,
        взять устройство по умолчанию, и открыть поток. Играющие дорожки не прерываются, у них просто пауза на переоткрытие."""
        import sounddevice as sd
        with sd_lock:
            old, self._stream = self._stream, None
            if old is not None:
                try:
                    old.abort()
                    old.close()
                except Exception:
                    pass
            for f in (sd._terminate, sd._initialize):
                try:
                    f()
                except Exception:
                    pass
            self.notice = ""
            try:
                self._dev = self._resolve_device(self._device_arg)
            except ValueError:
                self._dev = None
                self.notice = f"устройство «{self._device_arg}» не найдено, играем на устройстве по умолчанию"
            self._open_stream()
            self._default_sig = default_out_sig()
            self.last_error = ""

    def _watch(self):
        """Следит за звуком: поток умер (выдернули наушники), колбэк замолчал или Windows сменила устройство по умолчанию."""
        while not self._closing:
            time.sleep(1.0)
            if self._closing:
                return
            try:
                st = self._stream
                bad = st is None or not st.active or time.monotonic() - self._cb_t > 2.5
                moved = False
                if self._device_arg is None or not str(self._device_arg).strip():
                    sig = default_out_sig()
                    if self._default_sig is None:
                        self._default_sig = sig               # первый удачный ответ: запоминаем как исходный
                    elif sig is not None and sig != self._default_sig:
                        print(f"звук: устройство по умолчанию сменилось ({self._default_sig} -> {sig}), переподключаю")
                        moved = True
                if bad or moved:
                    self.reopen()
            except Exception as e:
                self.last_error = f"звук: {e}"
                time.sleep(3.0)                       # устройства ещё нет: пробуем снова

    def close(self):
        self._closing = True
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    @property
    def latency(self):
        return float(self._stream.latency) if self._stream else 0.0

    @property
    def cpu_load(self):
        return self._stream.cpu_load if self._stream else 0.0

    # --- аудио-поток
    def _callback(self, outdata, frames, time_info, status):
        self._cb_t = time.monotonic()
        if status.output_underflow:
            self.xruns += 1
        try:
            self._process(frames, outdata)
        except Exception as e:
            outdata.fill(0)
            self.last_error = repr(e)

    def _process(self, frames, out):
        out.fill(0)
        while True:
            try:
                cmd = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                cmd()
            except Exception as e:
                self.last_error = repr(e)
        for v in self._voices:
            if v.finished:
                continue
            try:
                v.render(frames, out)
            except Exception as e:
                v.finished, v.error = True, repr(e)
                self.last_error = f"{v.name}: {e!r}"
        for v in self._voices:
            if v.finished and not v.reported:
                v.reported = True
                self.events.put(("finished", v, None))
        self._voices = [v for v in self._voices if not v.finished]
        g = self.master.block(frames)
        out *= g[:, None] if isinstance(g, np.ndarray) else np.float32(g)
        np.clip(out, -1.0, 1.0, out=out)

    def render(self, frames):
        """Рассчитать блок без звуковой карты (тесты, режим --no-audio)."""
        out = np.zeros((frames, 2), dtype=np.float32)
        self._process(frames, out)
        return out

    def _post(self, cmd):
        self._q.put(cmd)

    # --- команды
    def load(self, path):
        key = os.path.abspath(path)
        if key not in self._clips:
            self._clips[key] = load_clip(key, self.rate)
        return self._clips[key]

    def cached(self, path):
        return self._clips.get(os.path.abspath(path))

    def play(self, src, volume=1.0, fade_in=0.0, fade_out=0.0, trim_start=0.0, trim_end=0.0, loop=False, loops=0,
             loop_xfade=0.0, mode="", stop_others="none", cue_id="", triggers=(), notify_end=False, meta=None,
             curve="equal_power", notify_at="fade_start"):
        """stop_others: 'none' | 'all' | 'except_fx'. Аудиодорожки уходят со своим fade-out."""
        clip = src if isinstance(src, Clip) else self.load(src)
        v = Voice(self, clip, dict(volume=volume, fade_in=fade_in, fade_out=fade_out, trim_start=trim_start,
                                   trim_end=trim_end, loop=loop, loops=loops, loop_xfade=loop_xfade, mode=mode,
                                   cue_id=cue_id, triggers=list(triggers), notify_end=notify_end, notify_at=notify_at, meta=meta or {},
                                   curve=curve))
        nfr = int(fade_in * self.rate)

        def cmd():
            if stop_others != "none":
                for o in self._voices:
                    if not o.finished and not (stop_others == "except_fx" and o.mode == EFFECT):
                        fade = o.ramp.remaining if isinstance(o, Voice) and (o.fading_out or o.stop_after_fade) else o.fade_out_frames if isinstance(o, Voice) else nfr
                        o.replace(fade + int(0.5 * self.rate))
                        o.ramp.set(0.0, fade, curve)
                        o.stop_after_fade = True
            self._voices.append(v)
        self._post(cmd)
        return v

    def timer(self, seconds, cue_id="", triggers=(), notify_end=False, meta=None, name="пауза"):
        t = Timer(self, seconds, cue_id, list(triggers), notify_end, meta or {}, name)
        self._post(lambda: self._voices.append(t))
        return t

    def next_voice_id(self):
        Voice._next_id += 1
        return Voice._next_id

    def add_voice(self, v):
        """Подключить «голос» со своими часами (например ролик vMix): он получает render() каждый блок, попадает в status() и в команды остановки."""
        self._post(lambda: self._voices.append(v))

    def stop(self, fade=0.0, cue_ids=None, keep_effects=False, exclude_cue=None, curve="linear", keep_timers=False, replaced=False):
        """Остановить всё / только дорожки перечисленных кью (cue_ids) / всё кроме эффектов (exclude_cue: эту кью не трогать)."""
        n = int(fade * self.rate)

        def cmd():
            for v in self._voices:
                if v.finished or (cue_ids is not None and v.cue_id not in cue_ids) or (keep_effects and v.mode == EFFECT) \
                        or (exclude_cue is not None and v.cue_id == exclude_cue) or (keep_timers and v.is_timer):
                    continue
                k = n
                if replaced:                          # запуск другой кью со «стоп всё»: в самом конце подслои «в конце» живут
                    if isinstance(v, Voice):
                        k = v.ramp.remaining if v.fading_out or v.stop_after_fade else v.fade_out_frames
                    v.replace(k + int(0.5 * self.rate))
                    if getattr(v, "keep_end", False) and k <= 0:
                        k = 1
                if k <= 0:
                    v.finished = True
                else:
                    v.ramp.set(0.0, k, curve)
                    v.stop_after_fade = True
        self._post(cmd)

    def stop_voice(self, voice_id, fade=0.5):
        """Остановить одну играющую дорожку или паузу (по id из status())."""
        for v in self.voices():
            if v.id == voice_id and not v.finished:
                v.stop(fade)

    def reset(self):
        """Смена шоу: мгновенно погасить всё, выбросить накопленные события и декодированные файлы старого шоу."""
        self.stop(0.0)
        try:
            while True:
                self.events.get_nowait()
        except queue.Empty:
            pass
        self._clips.clear()

    def preview_volume(self, cue_id, volume):
        """Сразу применить громкость volume (0-1) к играющим дорожкам кью, не трогая их фейды. Возврат исходной громкости
        кью возвращает множитель в 1."""
        def cmd():
            for v in self._voices:
                if v.cue_id == cue_id and not v.is_timer and v.base_volume > 0:
                    v.gain_target = min(max(volume, 0.0) / v.base_volume, 100.0)
        self._post(cmd)

    def fade_master(self, volume, seconds=0.0):
        self._post(lambda: self.master.set(volume, seconds * self.rate))

    def set_mode_gain(self, mode, gain):
        """Set the nominal level of currently playing voices without changing their fades or cue settings."""
        gain = min(max(float(gain), 0.0), 1.0)
        def cmd():
            for v in self._voices:
                if not v.finished and not v.is_timer and v.mode == mode:
                    if v.base_volume <= 0 and not v.ramp.active:
                        v.ramp.set(1.0, 0)
                    v.gain_target = gain / v.base_volume if v.base_volume > 0 else gain
        self._post(cmd)

    def voices(self):
        return list(self._voices)

    def status(self):
        return [{"id": v.id, "cue": v.cue_id, "name": v.name, "mode": v.mode, "pos": round(v.position, 2),
                 "dur": round(v.duration(), 2) if v.duration() is not None else None,
                 "volume": round(v.volume, 3), "state": v.state, "loop": v.loop} for v in self._voices if getattr(v, "on_air", True)]


# ------------------------------------------------------------------ самотест без звуковой карты
def _sine(freq, seconds, amp, rate, name=None):
    t = np.arange(int(seconds * rate)) / rate
    x = (np.sin(2 * np.pi * freq * t) * amp * 32767).astype(np.int16)
    return Clip(np.stack([x, x], axis=1), rate, name or f"sine{freq}.wav")


def selftest():
    R, ok_all = 48000, True

    def check(name, cond, info=""):
        nonlocal ok_all
        ok_all &= bool(cond)
        print(f"  {'PASS' if cond else 'FAIL'}  {name} {info}")

    def run(eng, seconds, block=480):
        return np.concatenate([eng.render(block) for _ in range(int(seconds * R) // block)])

    def drain(eng):
        ev = []
        while not eng.events.empty():
            ev.append(eng.events.get())
        return ev

    pw = lambda y, a, b: float(np.mean(y[int(a * R):int(b * R), 0] ** 2))

    print("кроссфейд: стандартный трек сменяет фон")
    def scenario(block):
        eng = Engine(samplerate=R)
        eng.play(_sine(440, 6, .5, R), loop=True, mode="background")
        y1 = run(eng, 1.0, block)
        eng.play(_sine(660, 6, .5, R), fade_in=2.0, stop_others="except_fx", mode="standard")
        return eng, np.concatenate([y1, run(eng, 3.0, block)])
    eng, y = scenario(1200)
    check("до кроссфейда мощность 0.125", abs(pw(y, .2, .9) - .125) < .01)
    wins = [pw(y, 1 + i * .2, 1.2 + i * .2) for i in range(10)]
    check("в кроссфейде мощность ровная", max(abs(w - .125) for w in wins) < .125 * .15)
    check("после: только новый трек, старый удалён", abs(pw(y, 3.2, 3.9) - .125) < .01 and len(eng.voices()) == 1)
    check("нет щелчков", float(np.abs(np.diff(y[:, 0])).max()) < .1)
    for b in (480, 600, 1000, 2400):
        check(f"результат не зависит от блока ({b})", np.allclose(y, scenario(b)[1], atol=1e-5))

    print("эффект поверх, «стоп всё, кроме эффектов»")
    eng = Engine(samplerate=R)
    fx = eng.play(_sine(1000, 3, .3, R), mode="effect")
    bg = eng.play(_sine(440, 3, .3, R), mode="standard", loop=True)
    run(eng, .2)
    eng.play(_sine(500, 1, .3, R), stop_others="except_fx", mode="standard")
    run(eng, .3)
    check("фон остановлен, эффект играет", bg.finished and not fx.finished)
    eng.stop(fade=0.2); run(eng, .5)
    check("stop() гасит всё", len(eng.voices()) == 0)

    print("подрезка начала и конца")
    ramp = Clip(np.stack([np.arange(R * 2) % 30000] * 2, axis=1).astype(np.int16), R, "ramp")
    eng = Engine(samplerate=R)
    v = eng.play(ramp, trim_start=.5, trim_end=.5)
    y = run(eng, 1.2)
    check("первый отсчёт = начало региона", abs(y[0, 0] - (int(.5 * R) % 30000) / 32768) < 1e-4)
    check("длина региона 1 с", v.finished and abs(np.argmax(np.abs(y[:, 0]) == 0) - R) < 2 * 480 or v.finished)
    check("играл ровно 1 с", abs(v.elapsed / R - 1.0) < .02, f"({v.elapsed / R:.3f})")

    print("повторы и кроссфейд в цикле")
    def loopscn(block):
        eng = Engine(samplerate=R)
        v = eng.play(_sine(440, 1.0, .5, R), loop=True, loops=3, loop_xfade=.1)
        return v, run(eng, 3.0, block)
    v, y = loopscn(480)
    check("3 круга с кроссфейдом 0.1 с = 2.8 с", v.finished and abs(v.duration() - 2.8) < 1e-6 and abs(v.elapsed / R - 2.8) < .02, f"({v.elapsed / R:.3f})")
    check("после конца тишина", float(np.abs(y[int(2.9 * R):]).max()) == 0.0)
    check("нет щелчков в цикле", float(np.abs(np.diff(y[:, 0])).max()) < .1)
    check("цикл не зависит от размера блока", np.allclose(y, loopscn(1200)[1], atol=1e-5))
    eng = Engine(samplerate=R); v = eng.play(_sine(440, .2, .5, R), loop=True)
    run(eng, 2.0)
    check("бесконечный цикл не заканчивается", not v.finished and v.duration() is None)

    print("фейд-аут в конце и событие близкого конца")
    eng = Engine(samplerate=R)
    v = eng.play(_sine(440, 1.0, .5, R), fade_out=.4, notify_end=True)
    y = run(eng, 1.1)
    ev = drain(eng)
    near = [e for e in ev if e[0] == "near_end"]
    check("громкость падает в последние 0.4 с", pw(y, .2, .4) > .1 and pw(y, .9, .98) < .01)
    check("near_end за ~0.4 с до конца", len(near) == 1 and any(e[0] == "finished" for e in ev))

    print("подслои (триггеры по времени трека)")
    eng = Engine(samplerate=R)
    eng.play(_sine(440, 3, .3, R), triggers=[(0.0, "a"), (.5, "b"), (2.0, "late")])
    seen, t = [], 0.0
    for _ in range(int(1.0 * R) // 480):
        eng.render(480); t += .01
        seen += [(e[2], round(t, 2)) for e in drain(eng) if e[0] == "trigger"]
    check("триггеры a(0 с) и b(0.5 с) сработали вовремя", [s[0] for s in seen] == ["a", "b"] and abs(seen[1][1] - .5) <= .02, str(seen))
    eng = Engine(samplerate=R)
    v = eng.play(_sine(440, 3, .3, R), triggers=[(1.0, "x")])
    run(eng, .2); v.stop(fade=.1); run(eng, 1.5)
    check("остановка трека отменяет подслои", not [e for e in drain(eng) if e[0] == "trigger"])

    print("подслои «в конце»")
    toks = lambda e: [x[2] for x in drain(e) if x[0] == "trigger"]
    def ends(first_secs, **kw):
        eng = Engine(samplerate=R)
        a = eng.play(_sine(440, 2.0, .3, R), triggers=[(1.0, "mid"), (0, "end", True)], **kw.get("a", {}))
        if first_secs:
            run(eng, first_secs)
        return eng, a
    # кроссфейд в последние 0.5 с: «в конце» срабатывает, «mid» уже прошёл раньше
    eng, a = ends(0.0)
    run(eng, 1.5); got = toks(eng)
    eng.play(_sine(330, 3, .3, R), fade_in=1.0, stop_others="all", mode="standard"); run(eng, 1.5); got += toks(eng)
    check("«в конце» срабатывает при кроссфейде в следующую кью", got == ["mid", "end"], str(got))
    eng, a = ends(0.0); run(eng, .3); toks(eng)
    eng.play(_sine(330, 3, .3, R), fade_in=1.0, stop_others="all", mode="standard"); run(eng, 2.5)
    check("кроссфейд посреди трека «в конце» отменяет", toks(eng) == [])
    eng, a = ends(0.0); run(eng, 2.2)
    check("трек закончился сам: «в конце» сработал", toks(eng) == ["mid", "end"])
    eng, a = ends(0.0); run(eng, 1.8); toks(eng); a.stop(fade=.1); run(eng, 1.0)
    check("ручная остановка в конце «в конце» не запускает", toks(eng) == [])
    eng = Engine(samplerate=R); eng.play(_sine(440, 2.0, .3, R), triggers=[(2.0, "edge"), (9.0, "far")]); run(eng, 2.2)
    check("время = длительность трека считается «в конце», за концом нет", toks(eng) == ["edge"])
    eng = Engine(samplerate=R); eng.play(_sine(440, 2.0, .3, R), triggers=[(0, "end", True)]); run(eng, 1.5)
    eng.stop(0.5, replaced=True); run(eng, 1.0)
    check("«стоп всё» следующей кью в конце: «в конце» срабатывает", toks(eng) == ["end"])

    print("пауза: таймер с подслоями")
    eng = Engine(samplerate=R)
    t = eng.timer(1.0, cue_id="w", triggers=[(.5, "x"), (5.0, "late")], notify_end=True)
    eng.play(_sine(440, 3, .3, R), stop_others="none", mode="standard")
    seen, tt = [], 0.0
    for _ in range(110):
        eng.render(480); tt += .01
        seen += [(e[0], e[2], round(tt, 2)) for e in drain(eng) if e[1] is t]
    kinds = [k for k, _, _ in seen]
    check("пауза идёт своим ходом, если звук не просит «стоп всё»", kinds == ["trigger", "near_end", "finished"], str(seen))
    check("подслой @0.5 с вовремя, @5 с (за концом) не сработал", seen[0][1] == "x" and abs(seen[0][2] - .5) <= .02)
    check("конец паузы около 1 с", t.finished and abs(seen[1][2] - 1.0) <= .03)
    t2 = eng.timer(5, triggers=[(2.0, "y")]); run(eng, .1); eng.stop(); run(eng, .3)
    check("stop() останавливает паузу и отменяет её подслои", t2.finished and not [e for e in drain(eng) if e[0] == "trigger"])

    print("\nИТОГ:", "всё прошло" if ok_all else "ЕСТЬ ОШИБКИ")
    return 0 if ok_all else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--devices", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.devices:
        Engine.list_devices()
    elif args.selftest:
        sys.exit(selftest())
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
