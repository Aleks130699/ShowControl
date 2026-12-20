"""Связь с vMix по TCP API (порт 8099). Только стандартная библиотека.

VmixClient   фоновый опрос состояния (XML: входы, длительность, позиция, состояние) и очередь команд.
VmixVoice    «голос» запущенного ролика. Живёт в движке рядом с дорожками и паузами, но время берёт из vMix:
             отсюда те же подслои по времени, «по завершении → дальше», группы, остановка и полоса прогресса, что у музыки.

Время внутри vMix-кью это позиция ролика: подслой с at=10 срабатывает, когда в vMix ролик дошёл до 10-й секунды.
"""
import queue
import socket
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET

from audio_engine import _fire_end, split_triggers

POLL_FAST = 0.1      # опрос, пока что-то играет: нужен для прогресса, подслоёв и конца ролика
POLL_IDLE = 1.0      # опрос в покое: только список входов и состояние связи
STALE = 1.5          # столько секунд позиция экстраполируется без свежего ответа vMix
END_LEAD = 0.03      # «скоро конец» за столько секунд до конца (как near_end у дорожки)
ARM_TIMEOUT = 3.0    # столько ждём, пока vMix отразит запуск в XML (он отстаёт от команд), потом берём что есть
FRESH_TOL = 0.35     # допуск при проверке «позиция в снимке не старше нашего запуска»


def _sec(v):
    try:
        return float(v or 0) / 1000.0
    except ValueError:
        return 0.0


class Snap:
    """Неизменяемый снимок состояния vMix. Подменяется целиком, поэтому читать его можно без блокировок."""
    __slots__ = ("ts", "ticket", "inputs", "by_key", "active", "preview", "air")

    def __init__(self, ts, ticket, inputs, active, preview, air=()):
        self.air = {active, *air}                       # номера входов в эфире: программа и оверлеи
        self.ts, self.ticket, self.inputs, self.active, self.preview = ts, ticket, inputs, active, preview
        self.by_key = {i["key"]: i for i in inputs}


def parse_state(body):
    """XML vMix -> (версия, редакция, входы, активный, превью)."""
    root = ET.fromstring(body)
    box = root.find("inputs")
    inputs = []
    for e in (box if box is not None else []):
        a = e.attrib
        if e.tag != "input" or not a.get("key"):
            continue
        inputs.append({
            "key": a["key"], "number": int(a.get("number") or 0), "type": a.get("type", ""),
            "title": a.get("title") or a.get("shortTitle") or (e.text or "").strip(),
            "state": a.get("state", ""), "pos": _sec(a.get("position")), "dur": _sec(a.get("duration")),
            "loop": (a.get("loop") or "").lower() == "true"})
    num = lambda tag: int(root.findtext(tag) or 0) if (root.findtext(tag) or "").strip().lstrip("-").isdigit() else 0
    return root.findtext("version", ""), root.findtext("edition", ""), inputs, num("active"), num("preview"), [int(o.text) for o in root.findall("overlays/overlay") if (o.text or "").strip().isdigit()]


class _Tcp:
    """Постоянное соединение с TCP API vMix. Строки оканчиваются на CRLF."""

    def __init__(self):
        self.sock, self.f, self.key = None, None, None

    def close(self):
        for x in (self.f, self.sock):
            try:
                if x:
                    x.close()
            except OSError:
                pass
        self.sock = self.f = self.key = None

    def request(self, host, port, line, timeout=2.0):
        """Отправить команду, вернуть (успех, текст ответа или XML в байтах)."""
        cmd = line.split(" ", 1)[0].encode()
        for attempt in (0, 1):
            sent = False
            try:
                if self.sock is None or self.key != (host, port):
                    self.close()
                    self.sock = socket.create_connection((host, port), timeout=timeout)
                    self.f, self.key = self.sock.makefile("rb"), (host, port)
                self.sock.sendall(line.encode("utf-8") + b"\r\n")
                sent = True
                while True:
                    head = self.f.readline()
                    if not head:
                        raise OSError("vMix закрыл соединение")
                    p = head.decode("utf-8", "replace").strip().split(" ", 2)
                    if p[0].encode() != cmd:
                        continue                  # приветствие VERSION и прочие сообщения
                    if p[0] == "XML":
                        return True, self.f.read(int(p[1])).strip()
                    return len(p) > 1 and p[1] == "OK", p[2] if len(p) > 2 else ""
            except (OSError, ValueError, IndexError):
                self.close()
                if attempt or (sent and cmd != b"XML"):     # отправленную функцию не повторяем
                    raise


class VmixClient:
    def __init__(self):
        self.enabled, self.host, self.port = False, "127.0.0.1", 8099
        self.connected, self.error = False, ""
        self.version = self.edition = ""
        self.snap = None
        self.done_ticket, self.failed = 0, {}        # выполненные пачки команд и ошибки по номеру пачки
        self._ticket = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._q = queue.Queue()
        self._tracked = []                            # голоса, ради которых нужен частый опрос
        self._cfg_gen = self._seen_gen = 0
        self._started = False

    # ---- настройка и потоки
    def configure(self, enabled, host, port):
        with self._lock:
            self.enabled, self.host, self.port = bool(enabled), (str(host).strip() or "127.0.0.1"), int(port)
            self._cfg_gen += 1
            if not self.enabled:
                self.connected, self.error, self.snap = False, "", None
            if self.enabled and not self._started:
                self._started = True
                threading.Thread(target=self._poll_loop, daemon=True, name="vmix-poll").start()
                threading.Thread(target=self._send_loop, daemon=True, name="vmix-send").start()
        self._wake.set()

    def wait_poll(self, timeout=2.5):
        """Подождать, пока опрос выполнится уже с новыми настройками (для кнопки «проверить связь»)."""
        end = time.monotonic() + timeout
        while self.enabled and self._seen_gen != self._cfg_gen and time.monotonic() < end:
            time.sleep(0.03)

    def track(self, voice):
        with self._lock:
            self._tracked.append(voice)
        self._wake.set()

    def _poll_loop(self):
        http_ = _Tcp()
        while True:
            t0 = time.monotonic()
            cfg = self._cfg_gen
            if self.enabled:
                before = self.done_ticket              # снимок, снятый после этого номера, уже содержит действие команд
                try:
                    ok, body = http_.request(self.host, self.port, "XML")
                    version, edition, inputs, active, preview, air = parse_state(body)
                    t1 = time.monotonic()
                    snap = Snap((t0 + t1) / 2, before, inputs, active, preview, air)    # момент снимка: середина запроса
                    with self._lock:
                        if self._cfg_gen == cfg:
                            self.snap, self.connected, self.error = snap, True, ""
                            self.version, self.edition = version, edition
                except Exception as e:
                    with self._lock:
                        if self._cfg_gen == cfg:
                            self.connected, self.error = False, f"{type(e).__name__}: {e}" if not str(e) else str(e)
                    http_.close()
            self._seen_gen = cfg
            with self._lock:
                self._tracked = [v for v in self._tracked if not v.finished]
                fast = bool(self._tracked)
            gap = POLL_FAST if fast else POLL_IDLE
            self._wake.wait(max(0.0, gap - (time.monotonic() - t0)))
            self._wake.clear()

    # ---- команды
    def send(self, cmds, on_fail=None):
        """Поставить в очередь пачку команд [(функция, {параметры})]. Выполняются строго по порядку. Возвращает номер пачки."""
        with self._lock:
            self._ticket += 1
            ticket = self._ticket
        self._q.put((ticket, list(cmds), on_fail))
        return ticket

    def _send_loop(self):
        http_ = _Tcp()
        while True:
            ticket, cmds, on_fail = self._q.get()
            err = ""
            for fn, params in cmds:
                line = f"FUNCTION {fn} {urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}".strip()
                try:
                    ok, text = http_.request(self.host, self.port, line)
                    if not ok:
                        err = f"vMix отклонил функцию {fn} ({text}): проверьте имя функции и параметры"
                except Exception as e:
                    err = f"нет связи с vMix: {e}"
                if err:
                    break
            if err:
                self.failed[ticket] = err
                if on_fail:
                    on_fail(err)
            self.done_ticket = ticket
            self._wake.set()                            # свежий снимок сразу после команд

    # ---- чтение
    def find(self, key, title=""):
        s = self.snap
        if s is None:
            raise RuntimeError(f"нет связи с vMix{': ' + self.error if self.error else ''}")
        if key and key in s.by_key:
            return s.by_key[key]
        match = [i for i in s.inputs if title and i["title"] == title]
        if match:
            return match[0]
        raise RuntimeError(f"вход «{title or key}» не найден в vMix")

    def duration_of(self, key, title=""):
        """Длительность ролика в секундах; None, если входа нет, это не ролик или он зациклен."""
        try:
            i = self.find(key, title)
        except RuntimeError:
            return None
        return round(i["dur"], 2) if i["dur"] > 0 and not i["loop"] else None

    def public(self):
        """Для интерфейса пульта: только то, что не меняется каждые 100 мс."""
        s = self.snap
        return {"enabled": self.enabled, "connected": self.connected, "error": self.error,
                "inputs": [{"key": i["key"], "number": i["number"], "title": i["title"], "type": i["type"],
                            "dur": round(i["dur"], 2) if i["dur"] > 0 else None, "loop": i["loop"]}
                           for i in (s.inputs if s else [])]}

    def status(self):
        s = self.snap
        return {"enabled": self.enabled, "connected": self.connected, "error": self.error, "version": self.version,
                "edition": self.edition, "inputs": self.public()["inputs"] if s else []}


class VmixHub:
    """Несколько vMix по именам: у каждого своё соединение, опрос и очередь команд."""

    def __init__(self):
        self.clients, self.order = {}, []      # отключённые клиенты остаются, чтобы не плодить потоки

    def configure(self, items):
        for name, c in self.clients.items():
            if name not in [i["name"] for i in items]:
                c.configure(False, c.host, c.port)
        for i in items:
            self.clients.setdefault(i["name"], VmixClient()).configure(i["enabled"], i["host"], i["port"])
        self.order = [i["name"] for i in items]

    def get(self, name=""):
        """Пустое имя: первый в списке. Неизвестное имя не подменяется другим компьютером."""
        name = name or (self.order[0] if self.order else "")
        return self.clients[name] if name in self.order else None

    def wait_poll(self):
        end = time.monotonic() + 2.5
        for n in self.order:
            self.clients[n].wait_poll(max(0.0, end - time.monotonic()))

    def public(self):
        return {"list": [{"name": n, **self.clients[n].public()} for n in self.order]}

    def status(self):
        return [{"name": n, **self.clients[n].status()} for n in self.order]


class _StopRamp:
    """У ролика в vMix нет затухания по аудио-рампе: любая остановка с затуханием просто останавливает ролик."""
    value, active = 1.0, False

    def __init__(self, voice):
        self.voice = voice

    def set(self, target, frames, curve="linear"):
        self.voice.finished = True

    def block(self, n):
        pass


class VmixVoice:
    """Запущенный из кью ролик vMix. Интерфейс такой же, как у Timer: движок вызывает render() каждый блок
    (в аудио-потоке, поэтому здесь никаких блокирующих вызовов), события уходят в engine.events."""
    is_timer, mode = True, "vmix"       # «стоп всё» останавливает, запуск нового трека или паузы нет

    def __init__(self, engine, client, inp, cue_id, triggers, notify_end, meta, ticket, restart=False):
        self.id, self.engine, self.client = engine.next_voice_id(), engine, client
        self.vkey, self.name, self.cue_id, self.meta, self.notify_end = inp["key"], inp["title"], cue_id, meta, notify_end
        self.loop = inp["loop"]
        timed, self.end_pending = split_triggers(triggers, inp["dur"] if inp["dur"] > 0 and not inp["loop"] else None)
        self.pending = sorted(timed)
        self.keep_end = False
        self.ticket, self.restart, self._t0 = ticket, restart, time.monotonic()
        self.ramp = _StopRamp(self)
        self.stop_after_fade = self.end_sent = self.reported = self.finished = False
        self.armed = self.natural = False
        self.on_air = self.was_air = False
        self.error = ""
        self._dur = inp["dur"]
        self._acc, self._prev, self._pos, self._ack = 0.0, 0.0, 0.0, None

    # ---- чтение состояния (UI и движок)
    position = property(lambda s: s._pos)
    volume = property(lambda s: 1.0)
    state = property(lambda s: "finished" if s.finished else "playing")

    def duration(self):
        return None if self.loop or self._dur <= 0 else self._dur

    # ---- команды
    def stop(self, fade=0.0, curve="linear"):
        self.engine._post(lambda: setattr(self, "finished", True))

    def fade_to(self, volume, seconds, stop=False, curve="linear"):
        self.client.send([("SetVolumeFade", {"Input": self.vkey, "Value": f"{round(max(volume, 0) * 100)},{int(seconds * 1000)}"})])

    def on_finished(self):
        """Вызывается ядром (не из аудио-потока), когда голос закончился. Если его остановили, ролик ставится на паузу."""
        if not self.natural and self.client.enabled:
            self.client.send([("Pause", {"Input": self.vkey})])

    def _fail(self, msg):
        self.error, self.natural, self.finished = msg, True, True
        self.engine.events.put(("vfail", self, msg))

    def end_window(self, frames):
        d = self.duration()
        return d is not None and (d - self._pos) * self.engine.rate <= frames

    def replace(self, frames):
        """Ролик сменила другая кью: в самом конце подслои «в конце» срабатывают сразу (ролик остановится мгновенно)."""
        if self.end_pending and self.end_window(frames):
            _fire_end(self)

    def _end(self):
        _fire_end(self)
        if self.notify_end and not self.end_sent:
            self.end_sent = True
            self.engine.events.put(("near_end", self, None))
        self.natural = self.finished = True

    # ---- каждый блок звука (аудио-поток)
    def render(self, n, out):
        c = self.client
        s = c.snap
        if s is None or not c.connected:
            self.error = "нет связи с vMix"
            return                                       # позиция стоит, пока связи нет
        self.error = ""
        fail = c.failed.get(self.ticket)
        if fail:
            return self._fail(fail)
        if s.ticket < self.ticket:
            return                                       # команды ещё не выполнены
        i = s.by_key.get(self.vkey)
        if i is None:
            return self._fail("вход пропал из vMix")
        self.on_air = i["number"] in s.air
        if self.on_air:
            self.was_air = True
        elif self.was_air:                               # ушёл из эфира: кью закончена, vMix не трогаем
            if self.end_window(int(1.5 * self.engine.rate)):
                _fire_end(self)
            self.natural = self.finished = True
            return
        now = time.monotonic()
        if not self.armed:
            # XML vMix отстаёт от команд: сразу после Restart/Play он может ещё показывать СТАРУЮ позицию и состояние.
            # Взводиться по такому снимку нельзя: подслои «позади» старой позиции отбрасываются навсегда.
            # Ждём снимок, где ролик идёт, а при Restart ещё и позиция не больше времени, прошедшего с нашего запуска.
            if self._ack is None:
                self._ack = now
            running = i["state"] == "Running"
            fresh = running and (not self.restart or i["pos"] <= now - self._t0 + FRESH_TOL)
            if not fresh and now - self._ack < ARM_TIMEOUT:
                return
            self.armed = True
            self._base = 0.0 if (self.restart and fresh) else i["pos"]    # с Restart ролик стартует с нуля: ничего не отбрасываем
            self.pending = [p for p in self.pending if p[0] >= self._base - 0.25]    # то, что уже позади, не срабатывает
        raw, run = i["pos"], i["state"] == "Running"
        if self.loop and raw < self._prev - 0.5:         # ролик зациклен: накапливаем время
            self._acc += self._prev
        self._prev = raw
        est = raw + (min(max(now - s.ts, 0.0), STALE) if run else 0.0)
        self._pos = self._acc + est
        lead = n / self.engine.rate
        while self.pending and self.pending[0][0] <= self._pos + lead:
            self.engine.events.put(("trigger", self, self.pending.pop(0)[1]))
        dur = i["dur"]
        if self.loop or dur <= 0:
            return                                       # зациклен или без длительности: сам не заканчивается
        self._dur = dur
        rem = dur - est
        if i["state"] == "Completed" or (i["state"] == "Paused" and rem <= 0.15 and raw > 0):
            self._end()
        elif run and rem <= END_LEAD:
            if self.notify_end and not self.end_sent:
                self.end_sent = True
                self.engine.events.put(("near_end", self, None))
            if rem <= -0.5:                              # vMix не сообщил «Completed»: не висим вечно
                self._end()
