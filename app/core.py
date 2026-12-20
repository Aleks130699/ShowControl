"""Ядро show-control: проект, типы кью, курсор, подслои, группы и автопереход. Про веб ничего не знает.

Типы кью (у каждого свои поля и исполнитель; новые типы подключаются через Show.register_type):
  audio     файл + параметры воспроизведения; режим (standard / background / effect) лишь задаёт пресет
  internal  внутренние команды: stop / fade для кью, группы или всего звука
  wait      пауза заданной длины; на её времени, как у трека, лежат подслои
  group     контейнер полноценных кью: run="all" (все сразу) или run="seq" (по очереди)
  midi      MIDI-сообщение (нота, CC, смена программы) в выбранный порт: так управляется Sunlite Suite 2; мгновенная кью
  mtc       MIDI Timecode: идёт заданное время или до остановки (у аудио таймкод включается галочкой)
  vmix      действие с входом vMix: запуск ролика (с переходом в эфир или без), пауза, эфир, превью, любая функция.
            Запущенный ролик ведёт себя как дорожка: длительность и прогресс из vMix, подслои по его времени, «по завершении»
Подслой (subs) это кью, привязанная ко времени трека или паузы: поле at = секунды от начала.
Ребёнок группы (children) это обычная кью внутри группы.
"""
import copy
import json
import os
import shutil
import threading
import urllib.parse
import uuid

import formatting
import mtc
import scenario
from artnetrouter import ArtNetVoice
from vmix import VmixVoice

PRESETS = {
    "standard":   dict(loop=False, loops=0, loop_xfade=0.0, fade_in=2.0, fade_out=2.0, on_start="all",        on_finish="stop"),
    "background": dict(loop=True,  loops=0, loop_xfade=0.0, fade_in=2.0, fade_out=0.0, on_start="except_fx", on_finish="stop"),
    "effect":     dict(loop=False, loops=0, loop_xfade=0.0, fade_in=0.0, fade_out=0.0, on_start="none",      on_finish="stop"),
}
DEFAULTS = {
    "audio": dict(mode="standard", file="", volume=1.0, trim_start=0.0, trim_end=0.0, **PRESETS["standard"],
                  mtc=False, mtc_out="", mtc_start="00:00:00:00", mtc_fps="25", next_when="fade_start", next_delay=0.0),
    # duration 0 = пока не остановят
    "mtc": dict(mtc_out="", mtc_start="00:00:00:00", mtc_fps="25", duration=0.0, on_start="none", on_finish="stop", next_delay=0.0),
    "internal": dict(action="stop", target="all", volume=0.0, fade=1.0, follow="none", delay=0.0, on_finish="stop", next_delay=0.0),
    "wait": dict(duration=5.0, on_start="none", on_finish="next", next_delay=0.0),
    "group": dict(run="all", on_start="none", on_finish="stop", next_delay=0.0),
    # msg: note (импульс: включить и через hold секунд выключить) / note_on / note_off / cc / pc
    # action: play / pause / program / preview / function; trans: none / Cut / Fade / Merge / Wipe / Zoom; params: «Ключ=значение&...»
    "vmix": dict(input="", input_title="", action="play", restart=True, trans="Fade", vm="", trans_ms=500, fn="", params="", on_start="none", on_finish="stop", next_delay=0.0),
    "artnet": dict(action="play", asset_kind="recording", asset_id="", asset_name="", fps=30, override=True, transition=0.0, on_start="none", on_finish="stop", next_delay=0.0),
    "midi": dict(out="", preset="", msg="note", channel=1, note=60, value=127, hold=0.1, follow="none", delay=0.0, on_start="none", on_finish="stop", next_delay=0.0),
}
COMMON = ("number", "name", "at", "at_end")   # at, at_end: только у подслоёв
KINDS = ("subs", "children")


def _triggers(subs):
    """Подслои для движка: (секунды, id, «в конце»)."""
    return [(float(s.get("at") or 0), s["id"], bool(s.get("at_end"))) for s in subs]


class Show:
    def __init__(self, engine, path):
        self.engine = engine
        self.path = os.path.abspath(path)
        self.dir = os.path.dirname(self.path)
        self.media = os.path.join(self.dir, "media")
        os.makedirs(self.media, exist_ok=True)
        self.name = "Show"
        self.cues, self.cursor = [], 0
        self.active = []                 # запущенные дорожки и паузы (для подсветки «играет»)
        self.errors, self.last_error = {}, ""
        self.script = {"text": "", "marks": [], "fmt": formatting.empty()}   # сценарий: сохраняется в show.json
        self.undo, self.redo = [], []                # снимки (кью + сценарий) для «Отменить» / «Повторить»; на диск не пишутся
        self.midi_btn = None                         # {"out","preset","label"}: задаётся из настроек программы
        self.script_at = {"pos": 0, "mark": None}    # позиция «мы здесь»: общая для всех пультов, на диск не пишется
        self.script_rev, self.text_rev = 0, 0        # по script_rev пульты понимают, что пора перечитать сценарий
        self.lock = threading.RLock()
        self.midi = None                 # MidiHub (именованные выходы из настроек), подключает server.py
        self.vmix = None                 # VmixClient, подключает server.py
        self.artnet = None               # Art-Net Router, подключает server.py
        self.clip = None                 # буфер копирования кью: {"cue": копия, "dir": папка шоу-источника}; общий для всех клиентов
        self.gen = 0                     # номер загруженного шоу: события от дорожек прежнего шоу игнорируются
        self.types = {}
        self.register_type("audio", DEFAULTS["audio"], self._run_audio)
        self.register_type("internal", DEFAULTS["internal"], self._run_internal, instant=True)
        self.register_type("wait", DEFAULTS["wait"], self._run_wait)
        self.register_type("group", DEFAULTS["group"], self._run_group)
        self.register_type("midi", DEFAULTS["midi"], self._run_midi, instant=True)
        self.register_type("vmix", DEFAULTS["vmix"], self._run_vmix)
        self.register_type("artnet", DEFAULTS["artnet"], self._run_artnet)
        self.register_type("mtc", DEFAULTS["mtc"], self._run_mtc)
        self.mtc = mtc.MtcSender(lambda: self.midi, lambda: self.engine.latency, self._mtc_failed)
        self.load()

    def register_type(self, name, defaults, runner, instant=False):
        """runner(cue, top, parent, then). instant=True: кью выполняется сразу и сама «заканчивается»;
        иначе исполнитель обязан вызвать then() по окончании (если then задан)."""
        self.types[name] = (defaults, runner, instant)

    # ---- проект
    @staticmethod
    def read_project(path):
        """Прочитать и привести к актуальному формату файл шоу. Состояние не трогает; при ошибке бросает исключение."""
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("cues", []), list):
            raise ValueError("это не файл шоу")
        return d

    def load(self):
        self.name = os.path.basename(self.dir) or "Show"
        self.cues = []
        self.script = {"text": "", "marks": [], "fmt": formatting.empty()}
        if os.path.exists(self.path):
            self._apply(self.read_project(self.path))

    def _apply(self, d):
        self.name = d.get("name") or self.name
        self.cues = [c for c in (self._migrate(c) for c in d.get("cues", [])) if c]
        self._normalize_tree(self.cues)
        self._sort_subs(self.cues)
        sc = d.get("script") if isinstance(d.get("script"), dict) else {}
        text = scenario.clean_text(sc.get("text"))
        marks = [m for m in sc.get("marks") or [] if isinstance(m, dict) and isinstance(m.get("start"), int)
                 and isinstance(m.get("quote"), str) and m.get("id") and m.get("cue")]
        # show.json могли поправить руками: метки, не совпавшие с текстом, ищутся заново
        scenario.relocate([m for m in marks if m.get("lost") or text[m["start"]:m.get("end")] != m["quote"]], text, text)
        fmt = formatting.clean(sc.get("fmt"), len(text))
        self.script, self.script_at = {"text": text, "marks": marks, "fmt": fmt}, {"pos": 0, "mark": None}
        self.script_rev += 1
        self.text_rev += 1

    def open_project(self, path):
        """Переключиться на другое шоу (файл show.json в своей папке): текущее сохраняется, звук гасится.
        Если файл не читается, остаётся прежнее шоу. Затем вызывающий делает preload_all (долго, вне блокировки)."""
        path = os.path.abspath(path)
        data = self.read_project(path)
        with self.lock:
            try:
                self.save()
            except OSError:
                pass
            self.engine.reset()
            self.path, self.dir = path, os.path.dirname(path)
            self.media = os.path.join(self.dir, "media")
            os.makedirs(self.media, exist_ok=True)
            self.name = os.path.basename(self.dir) or "Show"
            self.gen += 1
            self.cursor, self.active = 0, []
            self.errors, self.last_error = {}, ""
            self._apply(data)

    def rename(self, name):
        with self.lock:
            self.name = name
            self.save()

    @staticmethod
    def _migrate(c):
        """Проекты первого прототипа (одна универсальная кью) -> новые типы."""
        if "type" in c:
            return c
        a, base = c.get("action"), {k: c[k] for k in ("id", "number", "name") if k in c}
        if a in ("start", "crossfade"):
            mode = "background" if a == "crossfade" or c.get("loop") else "effect"
            return {**base, "type": "audio", **DEFAULTS["audio"], **PRESETS[mode], "mode": mode, "file": c.get("file", ""),
                    "volume": c.get("volume", 1.0), "fade_in": c.get("fade", PRESETS[mode]["fade_in"]), "subs": []}
        if a == "stop":
            return {**base, "type": "internal", **DEFAULTS["internal"], "action": "stop", "target": "all", "fade": c.get("fade", 1.0)}
        return None

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            data = {"name": self.name, "cues": self.cues}
            if self.script["text"] or self.script["marks"]:
                data["script"] = self.script
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def abs_file(self, cue):
        return os.path.join(self.dir, cue["file"])

    def preload_cue(self, cue):
        """Декодировать файлы кью, её подслоёв и детей заранее, чтобы запуск был мгновенным."""
        if cue.get("type") == "audio" and cue.get("file"):
            try:
                self.engine.load(self.abs_file(cue))
                self.errors.pop(cue["id"], None)
            except Exception as e:
                self.errors[cue["id"]] = f"файл: {e}"
        for key in KINDS:
            for x in cue.get(key, []):
                self.preload_cue(x)

    def preload_all(self, log=print):
        for i, c in enumerate(self.cues, 1):
            log(f"  загрузка {i}/{len(self.cues)}: {c.get('file') or c.get('name')}")
            self.preload_cue(c)

    # ---- события из аудио-потока: подслои, автопереход, цепочки групп
    def start(self):
        threading.Thread(target=self._event_loop, daemon=True, name="show-events").start()

    def _event_loop(self):
        while True:
            kind, v, tok = self.engine.events.get()
            try:
                if kind == "finished":                       # голос закончился: ролик vMix, который остановили, ставится на паузу
                    hook = getattr(v, "on_finished", None)
                    if hook:
                        hook()
                    continue
                if v.meta.get("gen") != self.gen or (v.meta.get("auto_cancelled") and kind == "near_end"):
                    continue
                if kind == "vfail":                          # команда vMix не прошла: показать ошибку, цепочку не подвешивать
                    self.errors[v.cue_id] = self.last_error = tok
                    if v.meta.get("then"):
                        v.meta["then"]()
                elif kind == "trigger":
                    cue = v.meta.get("subs", {}).get(tok)
                    if cue:
                        self._safe_run(cue, parent=v.cue_id)
                elif kind == "near_end":
                    if v.meta.get("then"):
                        v.meta["then"]()
                    elif v.meta.get("follow_id"):
                        self._follow(v.meta["follow_id"])
                    elif v.meta.get("top"):
                        self._schedule_follow(v.cue_id, float(v.meta.get("next_delay") or 0))
            except Exception as e:
                self.last_error = f"{kind}: {e}"

    def _follow(self, cue_id):
        with self.lock:
            i = next((k for k, c in enumerate(self.cues) if c["id"] == cue_id), None)
            if i is not None:
                self._launch(i + 1, automatic=True)

    def _schedule_follow(self, cue_id, delay=0.0):
        delay = max(0.0, float(delay or 0))
        if delay <= 0:
            self._follow(cue_id)
            return
        cue = next((c for c in self.cues if c["id"] == cue_id), None)
        timer = self.engine.timer(delay, cue_id=cue_id, name=((cue or {}).get("name") or "Кью") + " · ожидание автоперехода",
                                  notify_end=True, meta={"gen": self.gen, "follow_id": cue_id}, triggers=[])
        self.active.append(timer)

    def _cancel_auto_follows(self):
        """Ручной GO отменяет дальнейшие автоматические запуски, не останавливая текущие треки."""
        for voice in self.active:
            if voice.meta.get("top") or voice.meta.get("follow_id"):
                voice.meta["auto_cancelled"] = True
                if voice.meta.get("follow_id"):
                    voice.stop(0.0)

    # ---- выполнение
    def _run_audio(self, cue, top, parent=None, then=None):
        subs = cue.get("subs", [])
        f = lambda k, d=0.0: float(cue.get(k, d) or 0)
        when = cue.get("next_when", "fade_start")
        if when not in ("fade_start", "after_fade", "delay"):
            when = "fade_start"
        v = self.engine.play(
            self.engine.load(self.abs_file(cue)), volume=f("volume", 1.0), fade_in=f("fade_in"), fade_out=f("fade_out"),
            trim_start=f("trim_start"), trim_end=f("trim_end"), loop=bool(cue.get("loop")), loops=int(cue.get("loops") or 0),
            loop_xfade=f("loop_xfade"), mode=cue.get("mode", "") if parent is None else "effect",
            stop_others={"all": "all", "except_fx": "except_fx"}.get(cue.get("on_start"), "none") if parent is None else "none",
            cue_id=cue["id"], triggers=_triggers(subs),
            notify_end=bool((top and cue.get("on_finish") == "next") or then),
            notify_at="end" if when == "after_fade" else "fade_start",
            meta={"gen": self.gen, "top": top, "then": then, "next_delay": max(0.0, float(cue.get("next_delay") or 0)) if top else 0.0,
                  "subs": {s["id"]: s for s in subs}})
        self.active.append(v)
        if cue.get("mtc"):
            self._start_mtc(cue, v)

    def _start_mtc(self, cue, v):
        try:
            self.mtc.add(cue.get("mtc_out", ""), v, cue.get("mtc_start", ""), cue.get("mtc_fps", "25"), cue["id"])
        except Exception as e:                        # звук уже идёт: ошибка таймкода его не останавливает
            threading.Timer(0.05, self._mtc_error, args=(cue["id"], f"таймкод: {e}")).start()

    def _mtc_error(self, cue_id, message):
        self.errors[cue_id] = self.last_error = message

    def _mtc_failed(self, source, message):
        self._mtc_error(source.cue_id, message)
        if source.voice.is_timer:                     # кью «таймкод» без таймкода смысла не имеет
            source.voice.stop()

    def _run_mtc(self, cue, top, parent=None, then=None):
        if self.midi is None:
            raise RuntimeError("MIDI недоступен")
        self._on_start(cue, parent)
        if parent is None:
            self.engine.stop(0.0, cue_ids={cue["id"]})
        length = float(cue.get("duration") or 0)
        subs = cue.get("subs", [])
        v = self.engine.timer(
            length or 1e7, cue_id=cue["id"], name=cue.get("name") or "таймкод",
            triggers=_triggers(subs),
            notify_end=bool((top and cue.get("on_finish") == "next") or then),
            meta={"gen": self.gen, "top": top, "then": then, "next_delay": max(0.0, float(cue.get("next_delay") or 0)) if top else 0.0,
                  "subs": {s["id"]: s for s in subs}})
        v.endless = not length
        self.active.append(v)
        self._start_mtc(cue, v)

    def _on_start(self, cue, parent):
        """Общий пункт «при запуске» (стоп всё / всё кроме эффектов) для пауз и групп; у аудио это stop_others движка.
        Паузы (таймеры) тоже останавливаются. У подслоёв пункта нет."""
        mode = cue.get("on_start", "none")
        if parent is None and mode in ("all", "except_fx"):
            self.engine.stop(0.5, keep_effects=(mode == "except_fx"), replaced=True)

    def _run_wait(self, cue, top, parent=None, then=None):
        self._on_start(cue, parent)
        subs = cue.get("subs", [])
        v = self.engine.timer(
            max(float(cue.get("duration") or 0), 0.01), cue_id=cue["id"], name=cue.get("name") or "пауза",
            triggers=_triggers(subs),
            notify_end=bool((top and cue.get("on_finish") == "next") or then),
            meta={"gen": self.gen, "top": top, "then": then, "next_delay": max(0.0, float(cue.get("next_delay") or 0)) if top else 0.0,
                  "subs": {s["id"]: s for s in subs}})
        self.active.append(v)

    def _run_internal(self, cue, top, parent=None, then=None):
        e, t, fade = self.engine, cue.get("target", "all"), float(cue.get("fade") or 0)
        if cue.get("action") == "stop":
            if t == "all":                  # команда подслоя не гасит собственного родителя
                e.stop(fade, exclude_cue=parent)
            elif t == "except_fx":
                e.stop(fade, keep_effects=True, exclude_cue=parent)
            else:
                e.stop(fade, cue_ids=self._ids_of(t))
        elif cue.get("action") == "fade":
            ids = self._ids_of(t)
            for v in e.voices():
                if v.cue_id in ids:
                    v.fade_to(float(cue.get("volume") or 0), fade)

    def _run_midi(self, cue, top, parent=None, then=None):
        if self.midi is None:
            raise RuntimeError("MIDI недоступен")
        out = cue.get("out", "")
        self._on_start(cue, parent)
        spec = self.midi.preset(out, cue["preset"]) if cue.get("preset") else cue     # пресет выхода или сообщение, заданное в кью
        self.midi.play(out, spec, on_error=lambda e: setattr(self, "last_error", f"MIDI: {e}"))

    def _run_artnet(self, cue, top, parent=None, then=None):
        if self.artnet is None or not self.artnet.enabled:
            raise RuntimeError("Art-Net Router не настроен или выключен (Настройки → Art-Net Router)")
        self._on_start(cue, parent)
        action = cue.get("action", "play")
        if action == "stop":
            self.artnet.send("/api/rec", {"action": "stop_play"}, callback=lambda msg: self._artnet_failed(cue, msg))
            if then:
                then()
            elif top and cue.get("on_finish") == "next":
                self._schedule_follow(cue["id"], max(0.0, float(cue.get("next_delay") or 0)))
            return
        kind, ident = cue.get("asset_kind", "recording"), cue.get("asset_id", "")
        item = self.artnet.find(kind, ident)
        if not item:
            raise RuntimeError("Запись или снапшот не найдены: обновите список в настройках Art-Net Router")
        if kind == "recording":
            path, body = "/api/rec", {"action": "play", "id": ident, "fps": int(cue.get("fps") or 30),
                                          "override": bool(cue.get("override", True)), "transition": float(cue.get("transition") or 0)}
        else:
            path, body = "/api/preset", {"action": "play", "id": ident, "fps": int(cue.get("fps") or 30),
                                            "override": bool(cue.get("override", True)), "transition": float(cue.get("transition") or 0)}
        for old in self.active:
            if isinstance(old, ArtNetVoice) and not old.finished:
                old.natural = True
                old.stop()
        ticket = self.artnet.send(path, body, callback=lambda msg: self._artnet_failed(cue, msg))
        v = ArtNetVoice(self.engine, self.artnet, cue, item, ticket, self.gen, top, then)
        v.meta["subs"] = {s["id"]: s for s in cue.get("subs", [])}
        self.engine.add_voice(v)
        self.active.append(v)

    def _artnet_failed(self, cue, message):
        self.errors[cue["id"]] = message
        self.last_error = f"{cue.get('name') or cue['id']}: {message}"

    def _run_vmix(self, cue, top, parent=None, then=None):
        vm = self.vmix.get(cue.get("vm", "")) if self.vmix else None
        if vm is None or not vm.enabled:
            raise RuntimeError(f"vMix «{cue.get('vm') or 'по умолчанию'}» не настроен или выключен (Настройки → vMix)")
        action = cue.get("action", "play")
        fn = (cue.get("fn") or "").strip()
        if action == "function" and not fn:
            raise RuntimeError("не указана функция vMix")
        inp = vm.find(cue.get("input"), cue.get("input_title")) if (action != "function" or cue.get("input")) else None
        key = inp["key"] if inp else None
        trans = cue.get("trans") or "none"
        ms = int(float(cue.get("trans_ms") or 0))
        cmds, tracked, restarted = [], False, False
        self._on_start(cue, parent)

        def to_program(name):
            p = {"Input": key}
            if name != "Cut" and ms > 0:
                p["Duration"] = ms
            cmds.append((name, p))
        if action == "play":
            for old in self.active:                 # тот же ролик не дублируется (вместе с ещё не подключёнными)
                if getattr(old, "vkey", None) == key and old.client is vm:
                    old.natural = True             # без Pause вдогонку новому запуску
                    old.stop()
            if cue.get("restart") or (inp["state"] == "Completed" and not inp["loop"]):      # доигравший ролик всегда с начала
                cmds.append(("Restart", {"Input": key}))
                restarted = True
            cmds.append(("Play", {"Input": key}))
            if trans != "none":
                to_program(trans)
            tracked = inp["dur"] > 0                  # у ролика есть длительность: ведём его как дорожку
        elif action == "pause":
            cmds.append(("Pause", {"Input": key}))
            for v in self.engine.voices():            # кью, которая вела этот ролик, на этом заканчивается
                if getattr(v, "vkey", None) == key and v.client is vm and not v.finished:
                    v.stop()
        elif action == "program":
            to_program(trans if trans != "none" else "Cut")
        elif action == "preview":
            cmds.append(("PreviewInput", {"Input": key}))
        else:
            params = dict(urllib.parse.parse_qsl(cue.get("params") or "", keep_blank_values=True))
            if key:
                params.setdefault("Input", key)
            cmds.append((fn, params))
        if not tracked:                               # мгновенное действие: отправили и идём дальше
            vm.send(cmds, on_fail=lambda msg: self._vmix_failed(cue, msg))
            if then:
                then()
            elif top and cue.get("on_finish") == "next":
                self._schedule_follow(cue["id"], max(0.0, float(cue.get("next_delay") or 0)))
            return
        subs = cue.get("subs", [])
        v = VmixVoice(self.engine, vm, inp, cue_id=cue["id"], triggers=_triggers(subs),
                      notify_end=bool((top and cue.get("on_finish") == "next") or then),
                      meta={"gen": self.gen, "top": top, "then": then, "next_delay": max(0.0, float(cue.get("next_delay") or 0)) if top else 0.0,
                            "subs": {s["id"]: s for s in subs}}, ticket=vm.send(cmds),
                      restart=restarted)
        self.engine.add_voice(v)
        if len(self.vmix.order) > 1:                  # в списке «играет» видно, на каком vMix
            v.name = f"{cue.get('vm') or self.vmix.order[0]}: {v.name}"
        vm.track(v)
        self.active.append(v)

    def _vmix_failed(self, cue, msg):
        self.errors[cue["id"]] = msg
        self.last_error = f"{cue.get('name') or cue['id']}: {msg}"

    def _run_group(self, cue, top, parent=None, then=None):
        kids = cue.get("children", [])
        self._on_start(cue, parent)

        def done():
            if then:
                then()
            elif top and cue.get("on_finish") == "next":
                self._schedule_follow(cue["id"], max(0.0, float(cue.get("next_delay") or 0)))

        if not kids:
            return done()
        if cue.get("run") == "seq":        # по очереди: следующий стартует, когда закончился предыдущий
            def step(i):
                while i < len(kids):
                    if self.types[kids[i]["type"]][2]:     # мгновенная кью: выполнить и идти дальше
                        self._safe_run(kids[i])
                        i += 1
                    else:
                        self._safe_run(kids[i], then=lambda n=i + 1: step(n))
                        return
                done()
            step(0)
        else:                               # все сразу; группа заканчивается, когда закончились все
            left, lk = [len(kids)], threading.Lock()

            def child_done():
                with lk:
                    left[0] -= 1
                    last = left[0] == 0
                if last:
                    done()
            for k in kids:
                self._safe_run(k, then=child_done)

    def _is_active(self, cue):
        """True if the cue itself (or anything inside a group) currently has a live voice."""
        cue_ids = self._walk_ids(cue) if cue.get("type") == "group" else {cue["id"]}
        with self.lock:
            active_ids = {v.cue_id for v in self.active if not v.finished and getattr(v, "on_air", True)}
        return bool(active_ids & cue_ids)

    def _safe_run(self, cue, top=False, parent=None, then=None):
        if self._is_active(cue):
            if then:
                then()                                  # не зависать на уже активной кью внутри последовательной группы
            return False
        ok = True
        try:
            if parent is not None or not top:        # подслой, ребёнок группы: сценарий прыгает на их метку
                with self.lock:
                    self._script_follow(cue["id"])
            _, runner, _ = self.types[cue["type"]]
            runner(cue, top, parent, then)
            self.errors.pop(cue["id"], None)
            self.last_error = ""
        except Exception as e:
            ok = False
            self.errors[cue["id"]] = str(e)
            self.last_error = f"{cue.get('name') or cue['id']}: {e}"
        if then and (not ok or self.types.get(cue.get("type"), (0, 0, True))[2]):
            then()                          # сбойная и мгновенные кью не должны подвешивать цепочку
        return True

    def _launch(self, i, depth=0, automatic=False):
        """Запустить кью номер i списка, курсор переходит за неё; затем автопереход, если он настроен."""
        with self.lock:
            if not automatic:
                self._cancel_auto_follows()
            if not 0 <= i < len(self.cues):
                return
            cue = self.cues[i]
            self.cursor = i + 1
            self._script_follow(cue["id"])
            started = self._safe_run(cue, top=True)
            if not started:
                return
            if self.types[cue["type"]][2] and (cue.get("on_finish") == "next" or cue.get("follow") == "next"):
                # Generic next_delay coexists with legacy MIDI/internal follow+delay fields.
                delay = cue.get("next_delay") if cue.get("on_finish") == "next" else cue.get("delay")
                delay = max(0.0, float(delay or 0))
                if delay <= 0 and depth < 50:
                    self._launch(i + 1, depth + 1, automatic=True)
                elif delay > 0:
                    self._schedule_follow(cue["id"], delay)

    def go(self):
        self._launch(self.cursor)

    def fire(self, cue_id):
        with self.lock:
            found = self._find(cue_id)
            if found:
                cue, _, parent, kind = found
                self._safe_run(cue, top=kind is None, parent=parent["id"] if kind == "subs" else None)

    def rename_vmix(self, names):
        """Переименование подключений vMix {старое: новое} в кью открытого шоу."""
        def walk(cues):
            for c in cues:
                if c.get("type") == "vmix" and c.get("vm") in names:
                    c["vm"] = names[c["vm"]]
                for key in KINDS:
                    walk(c.get(key, []))
        self._edit(lambda: walk(self.cues), undo=False)

    def rename_midi(self, out_map, preset_map):
        """Переименования в настройках: выходы {старое: новое} и пресеты {(старый выход, старое имя): новое имя}.
        Применяется ко всем кью открытого шоу за один проход, поэтому обмен именами тоже работает."""
        def walk(cues):
            n = 0
            for c in cues:
                if c.get("mtc_out") in out_map:
                    c["mtc_out"] = out_map[c["mtc_out"]]; n += 1
                if c.get("type") == "midi":
                    old = c.get("out", "")
                    if c.get("preset") and (old, c["preset"]) in preset_map:
                        c["preset"] = preset_map[(old, c["preset"])]; n += 1
                    if old in out_map:
                        c["out"] = out_map[old]; n += 1
                for key in KINDS:
                    n += walk(c.get(key, []))
            return n
        with self.lock:
            n = walk(self.cues)
            if n:
                self.script_rev += 1
                self.save()
            return n

    def select(self, index):
        with self.lock:
            self.cursor = max(0, min(int(index), len(self.cues)))
            if self.cursor < len(self.cues):          # выбрали в очереди: позиция в сценарии идёт следом
                self._script_follow(self.cues[self.cursor]["id"])

    # ---- сценарий
    def _script_marks(self):
        """Все метки (инлайн и из разметки) по порядку в тексте. Потерянные и без кью в конце."""
        flat = []

        def walk(cues, top):
            for c in cues:
                flat.append((c, top))
                for key in KINDS:
                    walk(c.get(key, []), False)
        walk(self.cues, True)
        ids = {c["id"] for c, _ in flat}
        marks = [{**m, "tag": False, "missing": m["cue"] not in ids} for m in self.script["marks"]]
        marks += [{**m, "missing": m["cue"] is None} for m in scenario.parse_tags(self.script["text"], flat)]
        return sorted(marks, key=lambda m: (m["lost"], m["start"]))

    def _live_marks(self):
        return [m for m in self._script_marks() if not m["lost"] and not m["missing"]]

    def _script_follow(self, cue_id):
        """Запустили или выбрали кью: позиция прыгает на её метку (ближайшую ниже текущей, иначе последнюю выше)."""
        if not self.script["text"]:
            return
        own = [m for m in self._live_marks() if m["cue"] == cue_id]
        if own:
            m = next((m for m in own if m["start"] >= self.script_at["pos"]), own[-1])
            self.script_at = {"pos": m["start"], "mark": m["id"]}

    def _script_move(self, pos, mark=None):
        self.script_at = {"pos": pos, "mark": mark}
        self.cursor = scenario.cursor_for(pos, self._live_marks(), [c["id"] for c in self.cues], self.cursor)

    def script_goto(self, pos=None, line=0, mark=0, mark_id=None):
        """Оператор двигает «мы здесь»: pos = щелчок по тексту, line = ±1 строка, mark = ±1 метка, mark_id = щелчок по метке."""
        with self.lock:
            text, here = self.script["text"], self.script_at
            if mark_id is not None or mark:
                marks = self._live_marks()
                if mark_id is not None:
                    hit = next((m for m in marks if m["id"] == mark_id), None)
                else:
                    cur = next((k for k, m in enumerate(marks) if m["id"] == here["mark"]), None)
                    if cur is None:               # стоим между метками: вперёд берём первую отсюда, назад последнюю выше
                        k = sum(1 for m in marks if m["start"] < here["pos"]) - (mark < 0)
                    else:
                        k = cur + (1 if mark > 0 else -1)
                    hit = marks[k] if 0 <= k < len(marks) else None
                if hit:
                    self.script_at = {"pos": hit["start"], "mark": hit["id"]}
                    order = [c["id"] for c in self.cues]
                    if hit["cue"] in order:               # встали на метку: по GO пойдёт именно она
                        self.cursor = order.index(hit["cue"])
                return
            if line:                                      # по непустым строкам
                starts, at = [], 0
                for s in text.split("\n"):
                    if s.strip():
                        starts.append(at)
                    at += len(s) + 1
                if not starts:
                    return
                cur = max((k for k, s in enumerate(starts) if s <= here["pos"]), default=0)
                pos = starts[max(0, min(len(starts) - 1, cur + (1 if line > 0 else -1)))]
            if pos is not None:
                self._script_move(max(0, min(int(pos), len(text))))

    def set_script(self, text, fmt=None, fmt_base=None):
        """Новая редакция сценария: инлайн-метки переносятся по якорям. Возвращает отчёт."""
        text = scenario.clean_text(text)
        with self.lock:
            before = self._snap()
            old, at = self.script["text"], self.script_at["pos"]
            here = []
            if old and at < len(old):                     # «мы здесь» тоже переносим по якорю
                end = old.find("\n", at)
                try:
                    here = [scenario.anchor(old, at, end if end > at else len(old))]
                except ValueError:
                    pass
            kept, moved, lost = scenario.relocate(self.script["marks"], old, text)
            scenario.relocate(here, old, text)
            # fmt относится к тексту fmt_base (что загрузили или вставили), дальше текст могли поправить в поле
            base = old if fmt is None else scenario.clean_text(fmt_base if fmt_base is not None else text)
            fmt = self.script["fmt"] if fmt is None else formatting.clean(fmt, len(base))
            self.script["fmt"] = formatting.remap(fmt, base, text)
            self.script["text"] = text
            pos = here[0]["start"] if here and not here[0]["lost"] else min(at, len(text))
            self.script_at = {"pos": pos, "mark": None}
            self.text_rev += 1
            self.script_rev += 1
            self._push_undo(before)
            self.save()
            tags = [m for m in self._script_marks() if m["tag"]]
            return {"kept": kept, "moved": moved, "lost": lost, "tags": len(tags),
                    "unknown": [m["quote"] for m in tags if m["missing"]]}

    def script_mark(self, op, mark_id=None, cue=None, start=None, end=None, text_rev=None):
        """Инлайн-метки: add, move (на новое выделение), cue (сменить кью), delete."""
        with self.lock:
            before = self._snap()
            marks = self.script["marks"]
            m = next((m for m in marks if m["id"] == mark_id), None)
            if op != "add" and m is None:
                raise ValueError("метка не найдена")
            if op in ("add", "move"):
                if text_rev != self.text_rev:
                    raise ValueError("сценарий уже изменили с другого пульта: выделите место ещё раз")
                place = scenario.anchor(self.script["text"], start, end)
            if op in ("add", "cue") and not self._find(cue):
                raise ValueError("кью не найдена")
            if op == "add":
                marks.append({"id": uuid.uuid4().hex[:8], "cue": cue, **place})
            elif op == "move":
                m.update(place)
            elif op == "cue":
                m["cue"] = cue
            elif op == "delete":
                marks.remove(m)
            else:
                raise ValueError("неизвестная операция")
            self.script_rev += 1
            self._push_undo(before)
            self.save()

    def script_view(self):
        with self.lock:
            return {"text": self.script["text"], "marks": self._script_marks(), "fmt": self.script["fmt"],
                    "rev": self.script_rev, "text_rev": self.text_rev}

    # ---- поиск и правила вложенности
    def _find(self, cue_id, cues=None, parent=None, kind=None):
        """(кью, список, родительская кью, вид вложения: None / 'subs' / 'children') либо None."""
        lst = self.cues if cues is None else cues
        for c in lst:
            if c["id"] == cue_id:
                return c, lst, parent, kind
            for key in KINDS:
                if c.get(key):
                    hit = self._find(cue_id, c[key], c, key)
                    if hit:
                        return hit
        return None

    @staticmethod
    def _walk_ids(c):
        ids = {c["id"]}
        for key in KINDS:
            for x in c.get(key, []):
                ids |= Show._walk_ids(x)
        return ids

    def _ids_of(self, cue_id):
        """Кого затрагивают команды «остановить / громкость» с этой целью: у группы всё, что в ней (дети и их подслои),
        у трека или паузы только они сами (эффекты из подслоёв живут независимо)."""
        found = self._find(cue_id)
        return self._walk_ids(found[0]) if found and found[0].get("type") == "group" else {cue_id}

    @staticmethod
    def _normalize(cue, parent, kind):
        """Подслой: без номера; звук только как эффект, без «при запуске/завершении»; команда трека относится к этому
        треку (у паузы и группы своей громкости нет, там цель выбирается); автоперехода нет.
        Ребёнок группы: полноценная кью, но очередью управляет группа, поэтому у него нет «по завершении» и автоперехода."""
        if not parent:
            return
        if kind == "subs":
            cue["next_delay"] = 0.0
            cue.pop("number", None)
            if "on_start" in cue:
                cue["on_start"] = "none"
            if cue.get("type") == "audio":
                cue.update(mode="effect", on_start="none", on_finish="stop")
            elif cue.get("type") == "internal":
                cue.update(follow="none", delay=0.0)
                if parent.get("type") in ("audio", "vmix"):
                    cue["target"] = parent["id"]
            elif cue.get("type") == "midi":
                cue.update(follow="none", delay=0.0)
            elif cue.get("type") == "vmix":
                cue["on_finish"] = "stop"
        else:
            cue.pop("at", None)
            cue.pop("at_end", None)
            cue["next_delay"] = 0.0
            if cue.get("type") in ("internal", "midi"):
                cue.update(follow="none", delay=0.0, on_finish="stop")
            else:
                cue["on_finish"] = "stop"

    def _normalize_tree(self, cues, parent=None, kind=None):
        for c in cues:
            self._normalize(c, parent, kind)
            for key in KINDS:
                if c.get(key):
                    self._normalize_tree(c[key], c, key)

    def _sort_subs(self, cues):
        for c in cues:
            if c.get("subs"):
                c["subs"].sort(key=lambda x: (bool(x.get("at_end")), float(x.get("at") or 0)))
            for key in KINDS:
                self._sort_subs(c.get(key, []))

    # ---- правка списка (курсор остаётся на той же кью)
    # ---- отмена / повтор: снимок целиком (шоу небольшое), сравнивается до и после правки
    def _snap(self):
        cur = self.cues[self.cursor]["id"] if self.cursor < len(self.cues) else None
        return {"cues": copy.deepcopy(self.cues), "script": copy.deepcopy(self.script), "cur": cur}

    def _push_undo(self, before):
        if before["cues"] != self.cues or before["script"] != self.script:
            self.undo.append(before)
            del self.undo[:-50]
            self.redo.clear()

    def undo_step(self, redo=False):
        """Отменить (или повторить) последнюю правку кью или сценария. True, если было что менять."""
        with self.lock:
            src, dst = (self.redo, self.undo) if redo else (self.undo, self.redo)
            if not src:
                return False
            snap = src.pop()
            dst.append(self._snap())
            self.cues, self.script = snap["cues"], snap["script"]
            ids = [c["id"] for c in self.cues]
            self.cursor = ids.index(snap["cur"]) if snap["cur"] in ids else min(self.cursor, len(ids))
            self.script_rev += 1
            self.text_rev += 1
            self.save()
            for c in self.cues:
                self.preload_cue(c)
            return True

    def _edit(self, fn, undo=True):
        with self.lock:
            cur = self.cues[self.cursor]["id"] if self.cursor < len(self.cues) else None
            before = self._snap() if undo else None
            result = fn()
            self._sort_subs(self.cues)
            ids = [c["id"] for c in self.cues]
            self.cursor = ids.index(cur) if cur in ids else min(self.cursor, len(self.cues))
            self.script_rev += 1                      # номера и названия кью влияют на метки
            if before:
                self._push_undo(before)
            self.save()
            return result

    def add_cue(self, data, index=None, parent=None):
        def fn():
            t = data.get("type") if data.get("type") in self.types else "audio"
            pcue = self._find(parent)[0] if parent else None
            kind = None if not pcue else ("children" if pcue["type"] == "group" else "subs")
            container = self.cues if not pcue else pcue.setdefault(kind, [])
            cue = {"id": uuid.uuid4().hex[:8], "type": t, "number": str(len(container) + 1), "name": "", **self.types[t][0]}
            if t in ("audio", "wait", "vmix", "mtc", "artnet"):
                cue["subs"] = []
            if t == "group":
                cue["children"] = []
            if kind == "subs":
                cue["at"] = 0.0
            allowed = set(COMMON) | set(self.types[t][0])
            cue.update({k: v for k, v in data.items() if k in allowed})
            self._normalize(cue, pcue, kind)
            container.insert(len(container) if index is None else int(index), cue)
            return cue
        return self._edit(fn)

    def update_cue(self, cue_id, data):
        def fn():
            found = self._find(cue_id)
            if found:
                allowed = set(COMMON) | set(self.types[found[0]["type"]][0])
                found[0].update({k: v for k, v in data.items() if k in allowed})
                self._normalize(found[0], found[2], found[3])
                return found[0]
        return self._edit(fn)

    def delete_cue(self, ids):
        """Удалить кью (одну или несколько) вместе со всем вложенным; если выбрана и кью, и что-то в ней, хватит внешней."""
        if isinstance(ids, str):
            ids = [ids]

        def fn():
            for c, _, _ in self._pick(ids):
                found = self._find(c["id"])
                found[1][:] = [x for x in found[1] if x["id"] != c["id"]]
                for i in self._walk_ids(c):
                    self.errors.pop(i, None)
        self._edit(fn)

    def move_cue(self, cue_id, delta):
        def fn():
            found = self._find(cue_id)
            if found and found[3] != "subs":      # подслои сортируются по времени сами
                lst = found[1]
                i = next(k for k, c in enumerate(lst) if c["id"] == cue_id)
                j = i + int(delta)
                if 0 <= j < len(lst):
                    lst.insert(j, lst.pop(i))
        self._edit(fn)

    # ---- копирование, вырезание, вставка и перенос кью (буфер живёт в шоу: общий для всех клиентов и переживает смену шоу)
    def _flat(self, cues=None, parent=None, kind=None):
        """Все кью дерева в порядке показа: (кью, родитель, вид вложения)."""
        for c in (self.cues if cues is None else cues):
            yield c, parent, kind
            for key in KINDS:
                yield from self._flat(c.get(key, []), c, key)

    def _pick(self, ids):
        """Выбранные кью в порядке показа; если выбрана и кью, и что-то внутри неё, остаётся только внешняя."""
        want, covered, out = set(ids), set(), []
        for c, p, k in self._flat():
            under = bool(p) and p["id"] in covered
            if under or c["id"] in want:
                covered.add(c["id"])
                if not under:
                    out.append((c, p, k))
        return out

    def copy_cue(self, ids, cut=False):
        """Положить кью (со всем вложенным) в буфер. cut: при вставке оригиналы переносятся, а не копируются."""
        with self.lock:
            picked = self._pick(ids)
            if not picked:
                return 0
            if cut and any(k == "subs" for _, _, k in picked):
                raise ValueError("подслои можно только копировать: их место задаёт время")
            self.clip = {"cues": [copy.deepcopy(c) for c, _, _ in picked], "dir": self.dir, "cut": cut,
                         "ids": [c["id"] for c, _, _ in picked],
                         "kind": picked[0][2] if len({k for _, _, k in picked}) == 1 else "mixed"}
            return len(picked)

    def paste_cue(self, target_id=None, into=False):
        """Вставить из буфера: после выбранной кью (в её списке), при into внутрь группы (у трека, паузы и vMix-кью как
        подслой), без выбранной в конец основного списка. Вырезанное в этом же шоу переносится с прежними id."""
        def fn():
            clip = self.clip
            if not clip:
                raise ValueError("буфер пуст")
            if clip.get("cut") and clip["dir"] == self.dir and all(self._find(i) for i in clip["ids"]):
                moved = self._move(clip["ids"], target_id, "into" if into else "after" if target_id else "end")
                self.clip = None
                return moved
            return self._insert_copies(clip["cues"], clip["dir"], target_id, into)
        return self._edit(fn)

    def duplicate_cue(self, ids):
        """Копия каждой кью сразу после неё; буфер не трогается."""
        def fn():
            out = []
            for c, _, _ in self._pick(ids):
                out += self._insert_copies([c], self.dir, c["id"], False)
            return out
        return self._edit(fn)

    def move_to(self, ids, anchor, pos):
        """Перенос кью мышью: pos = before / after (рядом с anchor), into (в конец группы anchor), end (в конец списка)."""
        return self._edit(lambda: self._move(ids, anchor, pos))

    def _move(self, ids, anchor, pos):
        picked = self._pick(ids)
        if not picked:
            return []
        if any(k == "subs" for _, _, k in picked):
            raise ValueError("подслои переносятся временем (поле «Время»), а не мышью")
        cues = [c for c, _, _ in picked]
        if pos == "end" or not anchor:
            lst, parent, kind, pos = self.cues, None, None, "end"
        else:
            if anchor in {i for c in cues for i in self._walk_ids(c)}:
                if pos != "into" and anchor in {c["id"] for c in cues}:
                    return cues                          # на самое себя: ничего не меняется
                raise ValueError("кью нельзя поместить внутрь самой себя")
            a = self._find(anchor)
            if not a:
                raise ValueError("место вставки не найдено")
            if pos == "into":
                if a[0]["type"] != "group":
                    raise ValueError("внутрь можно только в группу")
                lst, parent, kind = a[0].setdefault("children", []), a[0], "children"
            elif a[3] == "subs":
                raise ValueError("рядом с подслоем кью поставить нельзя")
            else:
                lst, parent, kind = a[1], a[2], a[3]
        for c in cues:                                    # вынуть из старых мест, затем вставить одной пачкой
            old = self._find(c["id"])[1]
            old[:] = [x for x in old if x["id"] != c["id"]]
        if pos in ("before", "after"):
            idx = next(k for k, x in enumerate(lst) if x["id"] == anchor) + (pos == "after")
        else:
            idx = len(lst)
        lst[idx:idx] = cues
        for c in cues:
            self._fit_number(lst, c)
        self._normalize_tree(cues, parent, kind)
        return cues

    @staticmethod
    def _fit_number(lst, cue):
        """Номер не должен повторять соседей по списку: при совпадении берётся следующий свободный."""
        used = {str(x.get("number")) for x in lst if x is not cue}
        num = str(cue.get("number") or "")
        if not num or num in used:
            n = len(lst)
            while str(n) in used:
                n += 1
            num = str(n)
        cue["number"] = num

    def _import_file(self, src_dir, rel):
        """Файл кью из другого шоу: копируется в media этого (тот же файл по имени и размеру не дублируется)."""
        parts = rel.replace("\\", "/").split("/")
        src = os.path.join(src_dir, rel)
        if os.path.isabs(rel) or ".." in parts or not os.path.isfile(src):
            return rel
        stem, ext = os.path.splitext(rel)
        cand, n = os.path.join(self.dir, rel), 0
        while os.path.exists(cand):
            if os.path.getsize(cand) == os.path.getsize(src):
                return os.path.relpath(cand, self.dir).replace("\\", "/")
            n += 1
            cand = os.path.join(self.dir, f"{stem}_{n}{ext}")
        os.makedirs(os.path.dirname(cand), exist_ok=True)
        shutil.copy2(src, cand)
        return os.path.relpath(cand, self.dir).replace("\\", "/")

    def _clone_many(self, srcs, src_dir):
        """Копии кью для вставки: новые id у них и у всего вложенного; ссылки команд на кью внутри скопированного
        переставлены на копии (ссылки наружу остаются); файлы из другого шоу скопированы в media этого."""
        cues, ids = [copy.deepcopy(x) for x in srcs], {}

        def fresh(c):
            old, c["id"] = c["id"], uuid.uuid4().hex[:8]
            ids[old] = c["id"]
            for key in KINDS:
                for x in c.get(key, []):
                    fresh(x)

        def fix(c):
            if c.get("type") == "internal" and c.get("target") in ids:
                c["target"] = ids[c["target"]]
            if c.get("type") == "audio" and c.get("file") and src_dir != self.dir:
                c["file"] = self._import_file(src_dir, c["file"])
            for key in KINDS:
                for x in c.get(key, []):
                    fix(x)
        for c in cues:
            fresh(c)
        for c in cues:
            fix(c)
        return cues

    def _insert_copies(self, srcs, src_dir, target_id, into):
        found = self._find(target_id) if target_id else None
        if found and into:
            host = found[0]
            if host["type"] == "group":
                lst, parent, kind = host.setdefault("children", []), host, "children"
            elif host["type"] in ("audio", "wait", "vmix", "mtc", "artnet"):
                lst, parent, kind = host.setdefault("subs", []), host, "subs"
            else:
                raise ValueError("внутрь этой кью вставить нельзя")
            idx = len(lst)
        elif found:
            cur, lst, parent, kind = found
            idx = next(k for k, x in enumerate(lst) if x["id"] == cur["id"]) + 1
        else:
            lst, parent, kind, idx = self.cues, None, None, len(self.cues)
        if kind == "subs" and any(x.get("type") == "group" for x in srcs):
            raise ValueError("группу нельзя вставить подслоем")
        cues = self._clone_many(srcs, src_dir)
        for cue in cues:
            if kind == "subs":
                cue.pop("subs", None)                    # у подслоя своих подслоёв нет (пустой список, как у добавленного вручную)
                if cue["type"] in ("audio", "wait", "vmix", "mtc"):
                    cue["subs"] = []
                cue.setdefault("at", 0.0)
            else:
                cue.pop("at", None)
        lst[idx:idx] = cues
        if kind != "subs":
            for cue in cues:
                self._fit_number(lst, cue)
        self._normalize_tree(cues, parent, kind)
        return cues

    # ---- состояние для интерфейса
    def _view(self, c, alive, auto_cancelled):
        d = {**c, "error": self.errors.get(c["id"], ""), "auto_cancelled": c["id"] in auto_cancelled}
        if c.get("type") == "group":
            ids = self._walk_ids(c)
            d["playing"] = sum(1 for i in alive if i in ids)
            d["running"] = d["playing"] > 0
        else:
            d["running"] = c["id"] in alive
        if c.get("type") == "audio":
            clip = c.get("file") and self.engine.cached(self.abs_file(c))
            d["dur"] = round(max(clip.duration - float(c.get("trim_start") or 0) - float(c.get("trim_end") or 0), 0), 2) if clip else None
        if c.get("type") == "wait":
            d["dur"] = round(float(c.get("duration") or 0), 2)
        if c.get("type") == "mtc":
            d["dur"] = round(float(c.get("duration") or 0), 2) or None
        if c.get("type") == "vmix":
            vm = self.vmix.get(c.get("vm", "")) if self.vmix else None
            d["dur"] = vm.duration_of(c.get("input"), c.get("input_title")) if vm and c.get("action") == "play" else None
        for key in KINDS:
            if key in c:
                d[key] = [self._view(x, alive, auto_cancelled) for x in c[key]]
        return d

    def _clip_view(self):
        clip = self.clip
        if not clip:
            return None
        c = clip["cues"][0]
        return {"type": c["type"], "name": c.get("name", ""), "file": os.path.basename(c.get("file", "")),
                "count": len(clip["cues"]), "n": sum(len(self._walk_ids(x)) for x in clip["cues"]),
                "kind": clip.get("kind"), "cut": bool(clip.get("cut")), "ids": clip["ids"] if clip.get("cut") and clip["dir"] == self.dir else []}

    def midi_button(self):
        """Кнопка рядом со «СТОП»: шлёт заданный пресет MIDI-выхода (например Blackout)."""
        b = self.midi_btn
        if not b or self.midi is None:
            return
        try:
            self.midi.play(b["out"], self.midi.preset(b["out"], b["preset"]), on_error=lambda e: setattr(self, "last_error", f"MIDI: {e}"))
            self.last_error = ""
        except Exception as e:
            self.last_error = f"{b.get('label') or 'MIDI-кнопка'}: {e}"

    def state(self):
        with self.lock:
            self.active = [v for v in self.active if not v.finished]
            alive = [v.cue_id for v in self.active if getattr(v, "on_air", True)]
            auto_cancelled = {v.cue_id for v in self.active if v.meta.get("auto_cancelled")}
            return {"t": "state", "name": self.name, "show_id": os.path.basename(self.dir), "cursor": self.cursor, "cues": [self._view(c, alive, auto_cancelled) for c in self.cues],
                    "voices": [{**v, "tc": self.mtc.current(v["id"])} for v in self.engine.status()], "master": round(self.engine.master.target, 3), "presets": PRESETS,
                    "artnet": self.artnet.public() if self.artnet else {}, "vmix": self.vmix.public() if self.vmix else {"list": []}, "midi_outs": self.midi.names() if self.midi else [], "midi_presets": self.midi.preset_lists() if self.midi else {}, "xruns": self.engine.xruns, "error": self.last_error or self.engine.last_error,
                    "midi_btn": self.midi_btn, "undo": len(self.undo), "redo": len(self.redo), "clip": self._clip_view(), "script": {"rev": self.script_rev, **self.script_at}}
