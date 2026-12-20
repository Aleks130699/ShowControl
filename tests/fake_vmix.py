#!/usr/bin/env python3
"""Эмулятор vMix для проверки кью без настоящего vMix: тот же TCP API (XML состояния и функции управления).

    python tests/fake_vmix.py [--port 8099] [--speed 1.0]

Затем в Show Control: Настройки → vMix → включить, адрес 127.0.0.1, порт 8099 (или тот, что указали здесь).
Входы: два ролика (10 и 20 секунд), зацикленная заставка, камера, титр. Поддерживаются Play, Pause, PlayPause,
Restart, SetPosition, LoopOn/LoopOff, Cut/Fade/Merge/Wipe/Zoom/CutDirect/ActiveInput, PreviewInput, SetVolumeFade и др.
Все принятые команды печатаются в консоль. Только стандартная библиотека.
"""
import argparse
import socketserver
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import quoteattr

KNOWN = {"Play", "Pause", "PlayPause", "Restart", "SetPosition", "LoopOn", "LoopOff", "Loop", "Cut", "Fade", "Merge", "Wipe",
         "Zoom", "CutDirect", "ActiveInput", "PreviewInput", "SetVolumeFade", "SetVolume", "AudioOn", "AudioOff", "SetText",
         "OverlayInput1In", "OverlayInput1Out", "OverlayInput1"}
TRANSITIONS = {"Cut", "Fade", "Merge", "Wipe", "Zoom", "CutDirect", "ActiveInput"}


class FakeVmix:
    def __init__(self, speed=1.0, quiet=False):
        self.speed, self.quiet = speed, quiet
        self.lock = threading.Lock()
        self.log = []                                   # [(функция, {параметры})] всё принятое
        self.active = self.preview = 1
        self.inputs = []
        for title, typ, dur, loop in (("Intro", "Video", 10, False), ("Opening film", "Video", 20, False), ("Loop bg", "Video", 6, True),
                                      ("Camera 1", "Capture", 0, False), ("Lower third", "Xaml", 0, False)):
            self.inputs.append({"key": str(uuid.uuid4()), "type": typ, "title": title, "dur": dur * 1000, "loop": loop,
                                "state": "Paused", "pos": 0.0, "t0": time.monotonic()})

    def _tick(self, i):
        """Привести позицию ролика к текущему времени."""
        if i["state"] == "Running" and i["dur"]:
            now = time.monotonic()
            i["pos"] += (now - i["t0"]) * 1000 * self.speed
            i["t0"] = now
            if i["pos"] >= i["dur"]:
                if i["loop"]:
                    i["pos"] %= i["dur"]
                else:
                    i["pos"], i["state"] = i["dur"], "Completed"
        else:
            i["t0"] = time.monotonic()

    def xml(self):
        with self.lock:
            rows = []
            for n, i in enumerate(self.inputs, 1):
                self._tick(i)
                rows.append(f'<input key={quoteattr(i["key"])} number="{n}" type="{i["type"]}" title={quoteattr(i["title"])} '
                            f'shortTitle={quoteattr(i["title"])} state="{i["state"]}" position="{int(i["pos"])}" duration="{i["dur"]}" '
                            f'muted="False" loop="{i["loop"]}" selectedIndex="0">{i["title"]}</input>')
            return ('<vmix><version>27.0.0.0</version><edition>Pro</edition><inputs>' + "".join(rows) +
                    f'</inputs><overlays></overlays><preview>{self.preview}</preview><active>{self.active}</active>'
                    '<fadeToBlack>False</fadeToBlack></vmix>')

    def _input(self, ref):
        if ref in (None, ""):
            return None
        for n, i in enumerate(self.inputs, 1):
            if ref in (i["key"], i["title"], str(n)):
                return i
        raise KeyError(ref)

    def call(self, fn, q):
        """Выполнить функцию. Возвращает True, если vMix её принял (иначе HTTP 500)."""
        with self.lock:
            self.log.append((fn, dict(q)))
            if not self.quiet:
                print("  vMix <-", fn, {k: v for k, v in q.items() if k != "Function"})
            if fn not in KNOWN:
                return False
            try:
                i = self._input(q.get("Input"))
            except KeyError:
                return False
            if i:
                self._tick(i)
            if fn == "Play" and i:
                i["state"] = "Running"
            elif fn == "Pause" and i:
                i["state"] = "Paused"
            elif fn == "PlayPause" and i:
                i["state"] = "Paused" if i["state"] == "Running" else "Running"
            elif fn == "Restart" and i:
                i["pos"], i["state"] = 0.0, "Running"
            elif fn == "SetPosition" and i:
                i["pos"] = float(q.get("Value") or 0)
                if i["state"] == "Completed":
                    i["state"] = "Paused"
            elif fn in ("LoopOn", "LoopOff", "Loop") and i:
                i["loop"] = (fn == "LoopOn") or (fn == "Loop" and not i["loop"])
            elif fn in TRANSITIONS and i:
                self.active = self.inputs.index(i) + 1
            elif fn == "PreviewInput" and i:
                self.preview = self.inputs.index(i) + 1
            return True


def make_server(fake, port=8099, host="127.0.0.1"):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"VERSION OK 27.0.0.0\r\n")
            for raw in self.rfile:
                p = raw.decode("utf-8").strip().split(" ", 2)
                if p[0] == "XML":
                    body = fake.xml().encode("utf-8") + b"\r\n"
                    self.wfile.write(b"XML %d\r\n" % len(body) + body)
                elif p[0] == "FUNCTION" and len(p) > 1:
                    q = dict(urllib.parse.parse_qsl(p[2] if len(p) > 2 else "", keep_blank_values=True))
                    ok = fake.call(p[1], q)
                    self.wfile.write(b"FUNCTION OK Completed\r\n" if ok else b"FUNCTION ER Error\r\n")

    class S(socketserver.ThreadingTCPServer):
        daemon_threads, allow_reuse_address = True, True

    return S((host, port), H)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--speed", type=float, default=1.0, help="скорость воспроизведения (2 = вдвое быстрее)")
    a = ap.parse_args()
    f = FakeVmix(a.speed)
    print(f"Эмулятор vMix: 127.0.0.1:{a.port}  (Ctrl+C: выход)")
    for n, i in enumerate(f.inputs, 1):
        print(f"  {n}. {i['title']}  [{i['type']}]  {i['dur'] // 1000 or '-'} с{'  (loop)' if i['loop'] else ''}")
    try:
        make_server(f, a.port).serve_forever()
    except KeyboardInterrupt:
        pass
