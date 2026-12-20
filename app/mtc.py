"""MIDI Timecode (MTC). Один поток шлёт таймкод по часам дорожки или паузы движка.

Источник: всё, у чего есть finished, elapsed (кадры) и stamp = (time.monotonic(), elapsed на начало блока).
На один MIDI-выход идёт только один таймкод: новый вытесняет прежний, иначе приёмник получил бы кашу.
Протокол: при старте и скачке полный кадр (SysEx), дальше четвертькадры F1, 8 сообщений на 2 кадра.
Когда четвертькадры прекращаются, приёмник считает, что таймкод остановлен.
"""
import re
import sys
import threading
import time

#          номинальных кадров, настоящая частота, код в MTC
RATES = {"24": (24, 24.0, 0), "25": (25, 25.0, 1), "29.97df": (30, 30000 / 1001, 2), "30": (30, 30.0, 3)}


def parse(text, fps="25"):
    """"ЧЧ:ММ:СС:КК" (или без кадров) -> номер кадра от нуля."""
    nominal, _, code = RATES[fps]
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{1,2}):(\d{1,2})(?:[:;.](\d{1,2}))?\s*", str(text or ""))
    if not m:
        raise ValueError(f"таймкод «{text}»: нужен вид ЧЧ:ММ:СС:КК")
    h, mm, s, f = (int(x or 0) for x in m.groups())
    if h > 23 or mm > 59 or s > 59 or f >= nominal:
        raise ValueError(f"таймкод «{text}» вне диапазона (кадров в секунде: {nominal})")
    n = ((h * 60 + mm) * 60 + s) * nominal + f
    if code == 2:                                  # drop-frame: в начале минуты (кроме каждой десятой) нет кадров 0 и 1
        minutes = h * 60 + mm
        n -= 2 * (minutes - minutes // 10)
    return n


def split(frame, fps="25"):
    """Номер кадра -> (часы, минуты, секунды, кадры)."""
    nominal, _, code = RATES[fps]
    if code == 2:
        frame %= 24 * 6 * 17982
        tens, rest = divmod(frame, 17982)
        frame += 18 * tens + (2 * ((rest - 2) // 1798) if rest > 1 else 0)
    s, f = divmod(frame, nominal)
    return s // 3600 % 24, s // 60 % 60, s % 60, f


def text(frame, fps="25"):
    h, m, s, f = split(frame, fps)
    return f"{h:02d}:{m:02d}:{s:02d}{';' if fps == '29.97df' else ':'}{f:02d}"


def quarter(frame, piece, fps):
    """Четвертькадр номер piece (0-7) для кадра frame: [0xF1, данные]."""
    h, m, s, f = split(frame, fps)
    value = (f, f >> 4, s, s >> 4, m, m >> 4, h, (h >> 4) | (RATES[fps][2] << 1))[piece]
    return [0xF1, (piece << 4) | (value & 0x0F)]


def full_frame(frame, fps):
    h, m, s, f = split(frame, fps)
    return [0xF0, 0x7F, 0x7F, 0x01, 0x01, (RATES[fps][2] << 5) | h, m, s, f, 0xF7]


class _Source:
    def __init__(self, voice, start, fps, cue_id):
        self.voice, self.cue_id = voice, cue_id
        self.fps = fps if fps in RATES else "25"
        self.start_text, self.start = start, None      # разбирается в потоке, чтобы ошибка не мешала запуску звука
        self.last, self.frame = None, None

    def messages(self, seconds):
        """Что отправить, когда звучит секунда seconds от начала дорожки."""
        real = RATES[self.fps][1]
        q = int(max(seconds, 0.0) * real * 4)
        self.frame = self.start + q // 4
        if self.last is not None and q <= self.last and self.last - q <= 16:
            return []                                                  # часы чуть дрогнули: назад не идём
        if self.last is None or q - self.last > 8 or q < self.last:     # старт или скачок: полный кадр
            self.last = q
            return [full_frame(self.frame, self.fps)]
        out = [quarter(self.start + 2 * (k // 8), k % 8, self.fps) for k in range(self.last + 1, q + 1)]
        self.last = q
        return out


class MtcSender:
    def __init__(self, hub, latency=lambda: 0.0, on_error=None):
        """hub() -> MidiHub или None; latency() -> задержка звуковой карты в секундах."""
        self.hub, self.latency, self.on_error = hub, latency, on_error
        self.sources = {}                     # выход -> _Source
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.thread = None

    def add(self, out, voice, start, fps, cue_id):
        hub = self.hub()
        if hub is None:
            raise RuntimeError("MIDI недоступен")
        if not out and len(hub.names()) == 1:
            out = hub.names()[0]
        with self.lock:
            self.sources[out] = _Source(voice, start, fps, cue_id)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True, name="mtc")
                self.thread.start()
        self.wake.set()

    def current(self, voice_id):
        """Текущий таймкод дорожки строкой или None."""
        with self.lock:
            for s in self.sources.values():
                if s.voice.id == voice_id and s.frame is not None:
                    return text(s.frame, s.fps)
        return None

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            items = list(self.sources.items())
        for out, s in items:
            v = s.voice
            if v.finished:
                self._drop(out, s)
                continue
            stamp = getattr(v, "stamp", None)
            if stamp is None or now - stamp[0] > 0.5:         # ещё не заиграло или звук встал
                continue
            try:
                if s.start is None:
                    s.start = parse(s.start_text, s.fps)
                seconds = min(stamp[1] / v.rate_hz + now - stamp[0] - self.latency(), v.elapsed / v.rate_hz)
                if seconds < 0:
                    continue
                for msg in s.messages(seconds):
                    self.hub().raw(out, msg)
            except Exception as e:
                self._drop(out, s)
                if self.on_error:
                    self.on_error(s, f"таймкод: {e}")

    def _drop(self, out, source):
        with self.lock:
            if self.sources.get(out) is source:
                del self.sources[out]

    def _run(self):
        winmm = None
        if sys.platform == "win32":
            import ctypes
            winmm = ctypes.windll.winmm
        fine = False
        while True:
            if not self.sources:
                if fine and winmm:
                    winmm.timeEndPeriod(1)
                    fine = False
                self.wake.wait()
                self.wake.clear()
                continue
            if winmm and not fine:                    # четвертькадры идут каждые 8-10 мс: нужен точный таймер
                winmm.timeBeginPeriod(1)
                fine = True
            self.tick()
            time.sleep(0.002)
