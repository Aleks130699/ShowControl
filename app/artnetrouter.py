"""Связь с Art-Net Router: HTTP-команды и фоновый опрос состояния."""
import base64
import json
import queue
import threading
import time
import urllib.request

from audio_engine import _fire_end, split_triggers


class ArtNetClient:
    def __init__(self):
        self.enabled, self.url, self.password = False, 'http://127.0.0.1:8080', ''
        self.connected, self.error, self.snapshot = False, '', None
        self._generation = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._queue = queue.Queue()
        self._started = False
        self._ticket = self.done_ticket = 0
        self.failed = {}

    def configure(self, enabled, url, password):
        with self._lock:
            self.enabled, self.url, self.password = bool(enabled), url.rstrip('/'), password
            self.connected, self.error, self.snapshot = False, '', None
            self._generation += 1
            if not self._started:
                self._started = True
                threading.Thread(target=self._poll_loop, daemon=True, name='artnet-poll').start()
                threading.Thread(target=self._send_loop, daemon=True, name='artnet-send').start()
        self._wake.set()

    def _request(self, path, body=None):
        with self._lock:
            enabled, url, password = self.enabled, self.url, self.password
        if not enabled:
            raise RuntimeError('Art-Net Router выключен в настройках')
        data = json.dumps(body).encode('utf-8') if body is not None else None
        req = urllib.request.Request(url + path, data=data, headers={'Content-Type': 'application/json'})
        if password:
            req.add_header('Authorization', 'Basic ' + base64.b64encode((':' + password).encode()).decode())
        with urllib.request.urlopen(req, timeout=2) as response:
            result = json.loads(response.read(4 * 1024 * 1024))
        if not isinstance(result, dict):
            raise ValueError('Неверный ответ Art-Net Router')
        if result.get('ok') is False:
            raise ValueError(result.get('error') or 'Команда отклонена')
        return result

    def _poll_loop(self):
        while True:
            generation = self._generation
            if self.enabled:
                try:
                    before = self.done_ticket
                    s = self._request('/api/state')
                    if not isinstance(s.get('recordings'), list) or not isinstance(s.get('presets'), list):
                        raise ValueError('Это не API Art-Net Router')
                    with self._lock:
                        if generation == self._generation:
                            self.snapshot = (time.monotonic(), before, s)
                            self.connected, self.error = True, ''
                except Exception as e:
                    with self._lock:
                        if generation == self._generation:
                            self.connected, self.error = False, str(e)
            self._wake.wait(0.2 if self.snapshot and self.snapshot[2].get('player') else 1.0)
            self._wake.clear()

    def send(self, path, body, callback=None, expected=None):
        with self._lock:
            self._ticket += 1
            ticket = self._ticket
            generation = self._generation
        self._queue.put((ticket, generation, path, body, callback, expected))
        return ticket

    def _send_loop(self):
        while True:
            ticket, generation, path, body, callback, expected = self._queue.get()
            try:
                if generation != self._generation:
                    raise RuntimeError('Настройки Art-Net Router изменились')
                if expected is not None:
                    state = self._request('/api/state')
                    if (state.get('player') or {}).get('id') != expected:
                        self.done_ticket = ticket
                        self._wake.set()
                        continue
                self._request(path, body)
            except Exception as e:
                msg = 'Art-Net Router: ' + str(e)
                self.failed[ticket] = msg
                if callback:
                    callback(msg)
            self.done_ticket = ticket
            self._wake.set()

    def public(self):
        state = self.snapshot[2] if self.snapshot and self.connected else {}
        return {'enabled': self.enabled, 'connected': self.connected, 'error': self.error,
                'recordings': [{'id': x['id'], 'name': x['name'], 'dur': x.get('dur', 0), 'loop': x.get('loop', False)} for x in state.get('recordings', [])],
                'presets': [{'id': x['id'], 'name': x['name']} for x in state.get('presets', [])]}

    def find(self, kind, ident):
        key = 'recordings' if kind == 'recording' else 'presets'
        return next ( (x for x in self.public()[key] if x['id'] == ident), None )

    def status(self):
        return {'enabled': self.enabled, 'connected': self.connected, 'error': self.error}

    def wait_poll(self, timeout=2.5):
        end = time.monotonic() + timeout
        while self.enabled and not self.connected and time.monotonic() < end:
            time.sleep(0.03)


class _StopRamp:
    value, active = 1.0, False
    def __init__(self, voice):
        self.voice = voice
    def set(self, target, frames, curve='linear'):
        self.voice.finished = True
    def block(self, n):
        pass


class ArtNetVoice:
    is_timer, mode = True, 'artnet'
    def __init__(self, engine, client, cue, item, ticket, gen, top, then):
        self.id, self.engine, self.client = engine.next_voice_id(), engine, client
        self.cue_id, self.ident, self.name = cue['id'], cue['asset_id'], cue.get('name') or item['name']
        self.loop = bool(item.get('loop')) if cue['asset_kind'] == 'recording' else True
        self._dur = float(item.get('dur') or 0) / 1000
        timed, self.end_pending = split_triggers([(float(s.get('at') or 0), s['id'], bool(s.get('at_end'))) for s in cue.get('subs', [])], None if self.loop else self._dur or None)
        self.pending = sorted(timed)
        self.meta = {'gen': gen, 'top': top, 'then': then,
                     'next_delay': max(0.0, float(cue.get('next_delay') or 0)) if top else 0.0,
                     'subs': {s['id']: s for s in cue.get('subs', [])}}
        self.notify_end = bool((top and cue.get('on_finish') == 'next') or then)
        self.ticket, self.ramp = ticket, _StopRamp(self)
        self.finished = self.natural = self.end_sent = self.reported = False
        self.stop_after_fade = self.keep_end = False
        self.on_air = True
        self.error, self._pos, self.armed, self._ack = '', 0.0, False, None

    position = property(lambda s: s._pos)
    volume = property(lambda s: 1.0)
    state = property(lambda s: 'finished' if s.finished else 'playing')
    def duration(self):
        return None if self.loop or self._dur <= 0 else self._dur
    def stop(self, fade=0.0, curve='linear'):
        self.engine._post(lambda: setattr(self, 'finished', True))
    def fade_to(self, *args, **kwargs):
        pass
    def end_window(self, frames):
        d = self.duration()
        return d is not None and (d - self._pos) * self.engine.rate <= frames
    def replace(self, frames):
        if self.end_pending and self.end_window(frames):
            _fire_end(self)
    def on_finished(self):
        if not self.natural:
            self.client.send('/api/rec', {'action': 'stop_play'}, expected=self.ident)
    def render(self, n, out):
        c, snap = self.client, self.client.snapshot
        if self.ticket in c.failed:
            self.finished = self.natural = True
            self.engine.events.put(('vfail', self, c.failed[self.ticket]))
            return
        if not c.connected or not snap:
            self.error = 'Нет связи с Art-Net Router'
            return
        self.error = ''
        ts, ticket, state = snap
        if ticket < self.ticket:
            return
        p = state.get('player') or {}
        if p.get('id') != self.ident:
            if self.armed:
                self.finished = self.natural = True
                if self.duration() is not None and self._pos >= self._dur - 0.5:
                    _fire_end(self)
                    if self.notify_end and not self.end_sent:
                        self.end_sent = True
                        self.engine.events.put(('near_end', self, None))
                elif self.meta.get('then'):
                    self.engine.events.put(('vfail', self, 'Воспроизведение Art-Net было остановлено или заменено'))
            else:
                if self._ack is None:
                    self._ack = time.monotonic()
                elif time.monotonic() - self._ack > 3:
                    self.finished = self.natural = True
                    self.engine.events.put(('vfail', self, 'Art-Net Router не подтвердил запуск'))
            return
        self.armed = True
        self.loop = bool(p.get('loop')) if p.get('kind') == 'recording' else True
        self._pos = max(0, float(p.get('pos') or 0) / 1000)
        while self.pending and self.pending[0][0] <= self._pos:
            self.engine.events.put(('trigger', self, self.pending.pop(0)[1]))
        if self.duration() is not None and self._dur - self._pos <= 0.03 and self.notify_end and not self.end_sent:
            self.end_sent = True
            self.engine.events.put(('near_end', self, None))
