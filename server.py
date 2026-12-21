#!/usr/bin/env python3
"""Show-control: веб-пульт + аудио. Запуск:  python server.py [--project show/show.json] [--port 8090] [--lan]

pip install aiohttp numpy sounddevice soundfile pystray pillow     (pystray и pillow нужны только для иконки в трее)
--no-audio    работает без звуковой карты (движок считает звук «вхолостую»), удобно для отладки интерфейса.
--lan         открыть пульт для других устройств сети (планшет). Права из сети задаются в Настройки → Доступ из сети (управление / просмотр, пароли); с этого компьютера всегда полные.
--no-browser  не открывать браузер при запуске (так стартует автозапуск Windows).
--no-tray     без иконки в трее.
Настройки (порт, LAN, звук, MIDI-выходы): страница /settings, кнопка ⚙ в режиме редактора.
Порт, LAN, проект и устройство вывода запоминаются в settings.json; аргументы командной строки главнее.
Шоу: у каждого своя папка рядом с текущей (show.json + media). Выбор, сохранение, экспорт/импорт: кнопка «Шоу» в пульте.
Сборка в .exe: build_exe.bat
"""
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser

# Application modules are grouped in app/; keep this script as the stable root entry point.
APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

if "--list-midi" in sys.argv:                     # служебный вызов: список MIDI-портов «с нуля» (см. MidiHub.fresh_ports)
    import json
    from midi_out import MidiOut
    sys.stdout.write(json.dumps(MidiOut.ports()))
    sys.exit(0)

import argparse
import asyncio
import json
from aiohttp import web, WSMsgType

import access
import library
import scenario
import shell
from midi_in import MidiInput
from audio_engine import Engine, sd_lock, sig_info
from core import Show
from midi_out import MidiHub, MidiOut
from midi_feedback import MidiFeedback, VOLUME_ACTIONS
from vmix import VmixHub
from artnetrouter import ArtNetClient

STATIC = shell.resource("static")


async def run_blocking(fn, *a):
    return await asyncio.get_running_loop().run_in_executor(None, fn, *a)


def panel_state(app):
    state = app["show"].state()
    stopwatch = app["stopwatch"]
    elapsed = stopwatch["elapsed"] + (time.monotonic() - stopwatch["started"] if stopwatch["started"] is not None else 0)
    state["stopwatch"] = {"seconds": int(elapsed), "running": stopwatch["started"] is not None}
    return state


async def broadcast(app, force=False):
    msg = json.dumps(panel_state(app), ensure_ascii=False)
    if not force and msg == app["cache"]["last"]:
        return
    app["cache"]["last"] = msg
    for ws in list(app["clients"]):
        try:
            await ws.send_str(msg)
        except Exception:
            app["clients"].discard(ws)


async def broadcaster(app):
    while True:
        await asyncio.sleep(0.1)
        app["midi_feedback"].sync(app["settings"].get("midi_input") or {}, app["show"].engine, app["midi_feedback_out"])
        while True:
            try:
                direction = app["midi_script_moves"].get_nowait()
            except queue.Empty:
                break
            event = json.dumps({"t": "midi_script_move", "direction": direction,
                                "step": (app["settings"].get("midi_input") or {}).get("script_step", "paragraph")})
            ws = app.get("local_script_client")
            if ws is not None and not ws.closed:
                try:
                    await ws.send_str(event)
                except Exception:
                    app["local_script_client"] = None
        await broadcast(app)


def guard(need, page=False):
    """Обёртка обработчика: пускает, если роль клиента не ниже need. Нет права: у страницы показываем вход, у API 403."""
    def deco(h):
        async def wrapped(request):
            acc = request.app["access"]
            role, cookie = acc.resolve(request)
            if access.ROLES.get(role, 0) < access.ROLES[need]:
                if page:
                    return web.FileResponse(os.path.join(STATIC, "login.html"))
                return web.json_response({"ok": False, "error": "нет доступа", "denied": True}, status=403)
            res = h(request)
            if asyncio.iscoroutine(res):
                res = await res
            if cookie:
                res.set_cookie(access.COOKIE, cookie, httponly=True, samesite="Lax", max_age=30 * 86400)
            return res
        return wrapped
    return deco


async def whoami(request):
    return web.json_response({"ok": True, **request.app["access"].public(request)})


async def login_post(request):
    app = request.app
    try:
        d = await request.json()
    except Exception:
        d = {}
    role, pw = d.get("role"), d.get("pw")
    if role in ("edit", "control", "view") and app["access"].login_ok(role, pw):
        res = web.json_response({"ok": True, "role": role})
        res.set_cookie(access.COOKIE, app["access"].token(role), httponly=True, samesite="Lax", max_age=30 * 86400)
        return res
    await asyncio.sleep(0.8)                          # подбор пароля не ускоряем
    return web.json_response({"ok": False, "error": "неверный пароль или режим выключен"})


async def logout_post(request):
    res = web.json_response({"ok": True})
    res.del_cookie(access.COOKIE)
    return res


async def handle(app, m, role="full"):
    show, op = app["show"], m.get("op")
    if role == "view":
        raise PermissionError("режим «Просмотр»: управлять нельзя")
    if role == "control" and op not in access.CONTROL_OPS:
        raise PermissionError("режим «Управление»: правка шоу недоступна")
    if op == "stopwatch":
        stopwatch = app["stopwatch"]
        action = m.get("action")
        if action == "start" and stopwatch["started"] is None:
            stopwatch["started"] = time.monotonic()
        elif action == "pause" and stopwatch["started"] is not None:
            stopwatch["elapsed"] += time.monotonic() - stopwatch["started"]
            stopwatch["started"] = None
        elif action == "reset":
            stopwatch.update(elapsed=0.0, started=None)
        elif action not in ("start", "pause"):
            raise ValueError("неизвестная команда секундомера")
    elif op == "go":
        await run_blocking(show.go)
    elif op == "fire":
        await run_blocking(show.fire, m["id"])
    elif op == "select":
        show.select(m["index"])
    elif op == "midi_btn":
        await run_blocking(show.midi_button)
    elif op == "stop_all":
        show.engine.stop(fade=float(m.get("fade", 0.5)))
    elif op == "stop_voice":
        show.engine.stop_voice(int(m["voice"]), float(m.get("fade", 0.5)))
    elif op == "preview_volume":                  # живая подстройка из редактора, без сохранения и без рассылки
        show.engine.preview_volume(m["id"], float(m["volume"]))
        return
    elif op == "master":
        volume = float(m["volume"])
        show.engine.fade_master(volume, float(m.get("seconds", 0.1)))
    elif op in ("undo", "redo"):
        await run_blocking(show.undo_step, op == "redo")
    elif op in ("add", "update"):
        cue = (show.add_cue(m["cue"], m.get("index"), m.get("parent")) if op == "add"
               else show.update_cue(m["id"], m["cue"]))
        if cue:
            await run_blocking(show.preload_cue, cue)
            if op == "add" and m.get("select") and not m.get("parent"):      # новая кью вставлена «в текущую позицию»: очередь встаёт на неё
                show.select(next((i for i, c in enumerate(show.cues) if c["id"] == cue["id"]), show.cursor))
    elif op in ("copy", "cut"):
        show.copy_cue(m.get("ids") or [m["id"]], cut=op == "cut")
    elif op == "move_to":
        show.move_to(m["ids"], m.get("anchor"), m.get("pos", "after"))
    elif op in ("paste", "duplicate"):             # файлы из другого шоу копируются на диск, поэтому не в потоке событий
        cues = await run_blocking(show.paste_cue, m.get("target"), bool(m.get("into"))) if op == "paste" \
            else await run_blocking(show.duplicate_cue, m.get("ids") or [m["id"]])
        for cue in cues or []:
            await run_blocking(show.preload_cue, cue)
    elif op == "delete":
        show.delete_cue(m.get("ids") or [m["id"]])
    elif op == "move":
        show.move_cue(m["id"], m["delta"])
    elif op == "script_go":                        # позиция «мы здесь»
        show.script_goto(pos=m.get("pos"), line=int(m.get("line", 0)), mark=int(m.get("mark", 0)), mark_id=m.get("mark_id"))
    elif op == "script_mark":
        show.script_mark(m["do"], mark_id=m.get("id"), cue=m.get("cue"), start=m.get("start"), end=m.get("end"),
                         text_rev=m.get("text_rev"))
    await broadcast(app, force=True)


async def ws_handler(request):
    app = request.app
    role, _ = app["access"].resolve(request)
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    if role is None:
        await ws.send_str(json.dumps({"t": "role", "role": None}))
        return ws
    is_local = app["access"].is_local(request.remote)
    app["clients"].add(ws)
    if is_local and role != "view":
        app["local_script_client"] = ws
    await ws.send_str(json.dumps({"t": "role", "role": role, "local": is_local}))
    await ws.send_str(json.dumps(panel_state(app), ensure_ascii=False))
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    await handle(app, json.loads(msg.data), app["access"].resolve(request)[0] or "view")
                except Exception as e:
                    await ws.send_str(json.dumps({"t": "error", "error": str(e)}, ensure_ascii=False))
    finally:
        app["clients"].discard(ws)
        if app.get("local_script_client") is ws:
            app["local_script_client"] = None
    return ws


async def waveform_file(request):
    """Отдать редактору аудиофайл из каталога текущего шоу."""
    show = request.app["show"]
    root = os.path.realpath(show.dir)
    path = os.path.realpath(os.path.join(root, request.query.get("file", "")))
    try:
        if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
            raise web.HTTPNotFound()
    except ValueError:
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def upload(request):
    show = request.app["show"]
    name = os.path.basename(request.query.get("name", "file")) or "file"
    stem, ext = os.path.splitext(name)
    path, n = os.path.join(show.media, name), 1
    while os.path.exists(path):
        path, n = os.path.join(show.media, f"{stem}_{n}{ext}"), n + 1
    with open(path, "wb") as f:
        async for chunk in request.content.iter_chunked(1 << 20):
            f.write(chunk)
    rel = os.path.relpath(path, show.dir).replace("\\", "/")
    try:
        await run_blocking(show.engine.load, path)
    except Exception as e:
        if request.query.get("strict"):            # перетаскивание в список: нечитаемый файл не оставляем в media
            try:
                os.remove(path)
            except OSError:
                pass
            return web.json_response({"ok": False, "error": str(e)})
        return web.json_response({"ok": False, "error": str(e), "file": rel})
    return web.json_response({"ok": True, "file": rel})


async def script_get(request):
    return web.json_response(request.app["show"].script_view())


async def script_post(request):
    """Новый текст сценария. show_id защищает от записи в другое шоу, если его переключили, пока шла правка."""
    app = request.app
    try:
        m = await request.json()
        show = app["show"]
        async with app["lib_lock"]:
            if m.get("show_id") != os.path.basename(show.dir):
                raise ValueError("открыто уже другое шоу: сценарий не сохранён")
            report = await run_blocking(show.set_script, m.get("text", ""), m.get("fmt"), m.get("fmt_base"))
        await broadcast(app, force=True)
        return web.json_response({"ok": True, **report})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e) or type(e).__name__})


async def script_read(request):
    """Файл сценария -> текст. Ничего не сохраняет: сначала пользователь видит текст в редакторе."""
    try:
        data = bytearray()
        async for chunk in request.content.iter_chunked(1 << 20):
            data += chunk
            if len(data) > 30_000_000:
                raise ValueError("файл слишком большой")
        text, fmt = await run_blocking(scenario.read_file, bytes(data), request.query.get("name", ""))
        return web.json_response({"ok": True, "text": text, "fmt": fmt})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e) or type(e).__name__})


async def script_paste(request):
    """Вставка с оформлением (Google Docs, Word). Ничего не сохраняет, только готовит содержимое редактора."""
    try:
        m = await request.json()
        text, fmt, caret = await run_blocking(scenario.paste, m.get("current", ""), m.get("fmt"), m.get("base", ""),
                                              m.get("start", 0), m.get("end", 0), m.get("html", ""), m.get("plain", ""))
        return web.json_response({"ok": True, "text": text, "fmt": fmt, "caret": caret})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e) or type(e).__name__})


def show_root(app):
    return os.path.dirname(app["show"].dir)


def lib_state(app):
    return {"ok": True, "current": os.path.basename(app["show"].dir), "shows": library.list_shows(show_root(app))}


def switch_to(app, path):
    """Открыть шоу (файл show.json): блокирующая часть, вызывается в потоке."""
    show = app["show"]
    show.open_project(path)
    app["settings"]["project"] = show.path
    shell.save_settings(app["settings"])
    show.preload_all(log=lambda *_: None)


def lib_op(app, m):
    """Операции библиотеки. Выполняется в потоке под общим замком; возвращает True, если открытое шоу сменилось."""
    show, root, op = app["show"], show_root(app), m.get("op")
    name = (m.get("name") or "").strip()[:120]
    if op in ("new", "save_as", "rename") and not name:
        raise ValueError("введите название")
    if op == "save":
        show.save()
    elif op == "open":
        if os.path.basename(show.dir) != m.get("id"):
            switch_to(app, os.path.join(library.resolve(root, m.get("id")), library.FILE))
            return True
    elif op == "new":
        show.save()
        switch_to(app, library.create(root, name))
        return True
    elif op == "save_as":
        show.save()
        switch_to(app, library.copy(show.dir, root, name))
        return True
    elif op == "rename":
        d = library.resolve(root, m.get("id"))
        if d == show.dir:
            show.rename(name)
        else:
            library.rename(d, name)
    elif op == "delete":
        if os.path.basename(show.dir) == m.get("id"):
            raise ValueError("открытое шоу удалить нельзя: сначала откройте другое")
        library.trash(root, m.get("id"))
    else:
        raise ValueError("неизвестная операция")
    return False


async def shows_get(request):
    app = request.app
    return web.json_response(await run_blocking(lib_state, app))


async def shows_post(request):
    app = request.app
    try:
        m = await request.json()
        async with app["lib_lock"]:
            changed = await run_blocking(lib_op, app, m)
            res = await run_blocking(lib_state, app)
        await broadcast(app, force=True)
        return web.json_response({**res, "changed": changed})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e) or type(e).__name__})


async def export_show(request):
    app = request.app
    try:
        d = library.resolve(show_root(app), request.query.get("id") or os.path.basename(app["show"].dir))
        if d == app["show"].dir:
            await run_blocking(app["show"].save)
        tmp = library.temp_file(shell.data_dir())
        await run_blocking(library.export, d, tmp)
        title = library.title(d)
    except Exception as e:
        return web.Response(status=400, text=str(e))
    fname = library.slug(title) + ".zip"
    resp = web.StreamResponse(headers={
        "Content-Type": "application/zip", "Content-Length": str(os.path.getsize(tmp)),
        "Content-Disposition": "attachment; filename=\"show.zip\"; filename*=UTF-8''" + urllib.parse.quote(fname)})
    try:
        await resp.prepare(request)
        with open(tmp, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                await resp.write(chunk)
        await resp.write_eof()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return resp


async def import_show(request):
    app = request.app
    tmp = library.temp_file(shell.data_dir(), ".upload")
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.content.iter_chunked(1 << 20):
                f.write(chunk)
        async with app["lib_lock"]:
            path, name = await run_blocking(library.import_file, tmp, show_root(app))
            res = await run_blocking(lib_state, app)
        return web.json_response({**res, "imported": os.path.basename(os.path.dirname(path)), "name": name})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e) or type(e).__name__})
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def audio_devices():
    try:
        import sounddevice as sd
        with sd_lock:
            apis = sd.query_hostapis()
            return [f"{d['name']} [{apis[d['hostapi']]['name']}]" for d in sd.query_devices() if d["max_output_channels"] > 0]
    except Exception:
        return []


def settings_payload(app, fresh=None):
    """fresh: список MIDI-портов от свежего процесса (если спрашивали). Порты, которых нет в списке этого процесса,
    он открыть не может: winmm их не видит до перезапуска, поэтому ставим флаг midi.restart."""
    st, h = app["settings"], app["holder"]
    ports = app["show"].midi.ports()
    input_ports = MidiInput.ports()
    new = [p for p in (fresh or []) if p not in ports]
    return {"ok": True,
            "settings": {"port": st["port"], "lan": bool(st["lan"]), "device": st["device"] or "", "blocksize": st["blocksize"],
                         "midi_outs": [{**o, "presets": o.get("presets", [])} for o in st["midi_outs"]], "midi_input": st.get("midi_input", clean_midi_input({})), "vmix": [dict(v) for v in st["vmix"]], "artnet": dict(st.get("artnet") or {}), "autostart": shell.autostart_get(), "autostart_available": os.name == "nt"},
            "running_port": h["web"].port if "web" in h else None,
            "presets_file": shell.PRESETS_PATH,
            "vmix_status": app["show"].vmix.status(),
            "artnet_status": app["show"].artnet.status(),
            "restart": any(st[k] != h["boot"].get(k) for k in ("port", "lan", "device", "blocksize")),
            "devices": audio_devices(),
            "midi_btn": st.get("midi_btn"),
            "access": app["access"].cfg(), "ips": local_ips(), "port_now": h["web"].port if "web" in h else st["port"],
            "audio_notice": getattr(app["show"].engine, "notice", ""),
            "feedback_error": app["midi_feedback"].error,
            "audio_follow": dict(sig_info),
            "midi": {"ports": ports + new, "new": new, "outs": app["show"].midi.status(), "input_ports": input_ports, "input_status": app["show"].midi_input.status(), "learning": app.get("midi_learn")}}


MIDI_INPUT_DEFAULTS = {
    "go": ("note", 60), "stop": ("note", 61), "script_next": ("note", 62),
    "script_prev": ("note", 63), "cue_next": ("note", 64), "cue_prev": ("note", 65),
    "midi_btn": ("note", 66), "master": ("cc", 7), "standard": ("cc", 8),
    "effect": ("cc", 9), "background": ("cc", 10),
}


def clean_midi_input(raw):
    raw = raw if isinstance(raw, dict) else {}
    # Перенос старых действий «метка» на cue сохраняет пользовательские назначения 64/65.
    items = raw.get("bindings") if isinstance(raw.get("bindings"), dict) else {}
    items = dict(items)
    if "cue_next" not in items and "mark_next" in items:
        items["cue_next"] = items["mark_next"]
    if "cue_prev" not in items and "mark_prev" in items:
        items["cue_prev"] = items["mark_prev"]
    bindings = {}
    for action, (default_kind, default_number) in MIDI_INPUT_DEFAULTS.items():
        item = items.get(action, {})
        if not isinstance(item, dict):
            item = {}
        kind = item.get("kind", default_kind)
        if kind not in ("note", "cc", "pitch"):
            raise ValueError(f"MIDI: неверный тип сообщения для {action}")
        channel, number = int(item.get("channel", 1)), int(item.get("number", default_number))
        if not 1 <= channel <= 16 or not 0 <= number <= 127:
            raise ValueError(f"MIDI: канал 1–16 и номер 0–127 для {action}")
        if action in VOLUME_ACTIONS and kind == "note":
            raise ValueError(f"MIDI: громкость {action} должна использовать CC или Pitch Wheel")
        if action not in VOLUME_ACTIONS and kind == "pitch":
            raise ValueError(f"MIDI: команда {action} должна использовать Note или CC")
        maximum = 16383 if kind == "pitch" else 127
        low = int(item.get("min", 0))
        high = int(item.get("max", maximum))
        if not 0 <= low < high <= maximum:
            raise ValueError(f"MIDI: границы фейдера {action}: 0 ≤ min < max ≤ {maximum}")
        bindings[action] = ({"kind": kind, "channel": channel, "number": number,
                             "min": low, "max": high} if action in VOLUME_ACTIONS else
                            {"kind": kind, "channel": channel, "number": number})
    old_feedback = str(raw.get("feedback_out") or "")
    feedback_port = str(raw.get("feedback_port") or "")
    if not feedback_port and old_feedback:
        for output in raw.get("midi_outs", []):
            if isinstance(output, dict) and output.get("name") == old_feedback:
                feedback_port = str(output.get("port") or "")
                break
    return {"enabled": bool(raw.get("enabled", False)), "port": str(raw.get("port") or "")[:128],
            "feedback_enabled": bool(raw.get("feedback_enabled", False)), "feedback_port": feedback_port[:128],
            "script_step": raw.get("script_step") if raw.get("script_step") in ("paragraph", "2", "3") else "paragraph",
            "bindings": bindings}


def midi_input_message(app, status, d1, d2):
    status_kind, channel = status & 0xF0, (status & 0x0F) + 1
    if status_kind == 0x90 and d2 > 0:
        kind, number, raw_value = "note", d1, d2
    elif status_kind == 0xB0:
        kind, number, raw_value = "cc", d1, d2
    elif status_kind == 0xE0:
        kind, number, raw_value = "pitch", 0, (d2 << 7) | d1
    else:
        return
    learn = app.get("midi_learn")
    if learn:
        if learn in VOLUME_ACTIONS and app["midi_feedback"].is_echo(status, d1, d2):
            return
        if learn in VOLUME_ACTIONS and kind == "note":
            return
        if learn not in VOLUME_ACTIONS and kind == "pitch":
            return
        app["settings"]["midi_input"]["bindings"][learn] = {"kind": kind, "channel": channel, "number": number}
        app["midi_learn"] = None
        shell.save_settings(app["settings"])
        app["midi_action_event"].set()
        return
    cfg = app["settings"].get("midi_input") or {}
    if not cfg.get("enabled"):
        return
    for action, bind in cfg.get("bindings", {}).items():
        if bind["kind"] != kind or bind["channel"] != channel or (kind != "pitch" and bind["number"] != number):
            continue
        show = app["show"]
        if action in VOLUME_ACTIONS:
            if app["midi_feedback"].is_echo(status, d1, d2):
                return
            maximum = 16383 if kind == "pitch" else 127
            low = int(bind.get("min", 0)); high = int(bind.get("max", maximum))
            value = max(0.0, min(1.0, (raw_value - low) / (high - low)))
            if action == "master":
                show.engine.fade_master(value, 0.1)
            else:
                show.engine.set_mode_gain(action, value)
        elif kind == "note" or (kind == "cc" and raw_value > 0):
            if action == "go":
                show.go()
            elif action == "stop":
                show.engine.stop(fade=0.5)
            elif action == "script_next":
                app["midi_script_moves"].put(1)
            elif action == "script_prev":
                app["midi_script_moves"].put(-1)
            elif action == "cue_next":
                show.select(show.cursor + 1)
            elif action == "cue_prev":
                show.select(show.cursor - 1)
            elif action == "midi_btn":
                threading.Thread(target=show.midi_button, daemon=True).start()
            app["midi_feedback"].pulse(action)
        app["midi_action_event"].set()
        break


MIDI_MSGS = ("note", "note_on", "note_off", "cc", "pc")


def clean_preset(p, out_name):
    name = str(p.get("name") or "").strip()[:40]
    if not name:
        raise ValueError(f"у пресета выхода «{out_name}» должно быть имя")
    msg = p.get("msg") or "note"
    if msg not in MIDI_MSGS:
        raise ValueError(f"пресет «{name}»: неизвестный тип сообщения")

    def iv(key, lo, hi, label, default=0):
        raw = p.get(key)
        v = int(float(default if raw in (None, "") else raw))
        if not lo <= v <= hi:
            raise ValueError(f"пресет «{name}»: {label} должен быть от {lo} до {hi}")
        return v
    return {"name": name, "msg": msg, "channel": iv("channel", 1, 16, "канал", 1), "note": iv("note", 0, 127, "номер ноты / контроллера"),
            "value": iv("value", 0, 127, "velocity / значение", 127), "hold": max(0.0, float(p.get("hold") or 0))}


def clean_midi_btn(b, outs):
    """Кнопка у «СТОП»: выход и пресет должны существовать. Пустой выход = кнопки нет."""
    if not isinstance(b, dict) or not b.get("out"):
        return None
    out = next((o for o in outs if o["name"] == b["out"]), None)
    if out is None:
        raise ValueError("для кнопки не найден MIDI-выход")
    if b.get("preset") not in [q["name"] for q in out.get("presets", [])]:
        raise ValueError("для кнопки не найден пресет выбранного выхода")
    color = str(b.get("color") or "#3b82f6").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("цвет кнопки должен быть в формате #RRGGBB")
    return {"out": b["out"], "preset": b["preset"], "label": str(b.get("label") or b["preset"]).strip()[:24], "color": color}


def clean_outs(raw):
    """Проверить MIDI-выходы и пресеты из настроек. Возвращает (выходы, переименования выходов, переименования пресетов)."""
    outs, seen, out_ren, pre_ren = [], set(), {}, {}
    for o in raw:
        name, port = str(o.get("name") or "").strip()[:40], str(o.get("port") or "").strip()
        if not name:
            raise ValueError("у MIDI-выхода должно быть имя")
        if name.lower() in seen:
            raise ValueError(f"имя «{name}» повторяется: имена выходов должны быть разными")
        seen.add(name.lower())
        was, presets, pseen = o.get("was") or "", [], set()
        for q in o.get("presets") or []:
            c = clean_preset(q, name)
            if c["name"].lower() in pseen:
                raise ValueError(f"выход «{name}»: пресет «{c['name']}» повторяется")
            pseen.add(c["name"].lower())
            presets.append(c)
            if was and q.get("was") and q["was"] != c["name"]:
                pre_ren[(was, q["was"])] = c["name"]
        outs.append({"name": name, "port": port, "presets": presets})
        if was and was != name:
            out_ren[was] = name
    return outs, out_ren, pre_ren


async def midi_learn_post(request):
    app = request.app
    try:
        action = (await request.json()).get("action")
        if action not in MIDI_INPUT_DEFAULTS:
            raise ValueError("неизвестное MIDI-действие")
        app["midi_learn"] = action
        app["midi_action_event"].clear()
        return web.json_response({"ok": True, "learning": action})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def midi_learn_cancel(request):
    request.app["midi_learn"] = None
    return web.json_response({"ok": True})


async def settings_get(request):
    app = request.app
    fresh = await run_blocking(MidiHub.fresh_ports) if request.query.get("fresh") else None
    return web.json_response(settings_payload(app, fresh))


async def audio_reconnect(request):
    """Переподключить звук: заново найти устройства (в том числе новое «по умолчанию») и открыть поток."""
    app = request.app
    try:
        eng = app["show"].engine
        if getattr(eng, "_started", False):
            await run_blocking(eng.reopen)
        return web.json_response(settings_payload(app))
    except Exception as e:
        return web.json_response({**settings_payload(app), "ok": False, "error": str(e) or type(e).__name__})


async def restart_post(request):
    """Перезапустить программу (то же, что «Перезапустить» в трее)."""
    cb = request.app["holder"].get("restart")
    if cb is None:
        return web.json_response({"ok": False, "error": "перезапуск недоступен"})
    asyncio.get_running_loop().call_later(0.3, cb)
    return web.json_response({"ok": True})


async def settings_post(request):
    app = request.app
    st = app["settings"]
    try:
        m = await request.json()
        new = {}
        if "port" in m:
            new["port"] = int(m["port"])
            if not 1024 <= new["port"] <= 65535:
                raise ValueError("порт должен быть от 1024 до 65535")
        if "lan" in m:
            new["lan"] = bool(m["lan"])
        if "device" in m:
            new["device"] = str(m["device"] or "").strip() or None
        if "blocksize" in m:
            new["blocksize"] = int(m["blocksize"])
            if new["blocksize"] not in (128, 256, 512, 1024, 2048, 4096):
                raise ValueError("размер буфера: 128, 256, 512, 1024, 2048 или 4096")
        if "access" in m:
            new["access"] = access.clean(m["access"])
            if new["access"]["edit"]["on"] and not new["access"]["edit"]["pw"]:
                raise ValueError("для режима «Редактор» нужен пароль")
        if "artnet" in m:
            a = m["artnet"] or {}
            url = str(a.get("url") or "http://127.0.0.1:8080").strip().rstrip("/")
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
                raise ValueError("укажите адрес Art-Net Router, например http://127.0.0.1:8080")
            new["artnet"] = {"enabled": bool(a.get("enabled")), "url": url[:300], "password": str(a.get("password") or "")[:100]}
        vm_ren = {}
        if "vmix" in m:
            items = []
            for v in m["vmix"] or []:
                name = str(v.get("name") or "").strip()[:40]
                host, port = str(v.get("host") or "127.0.0.1").strip()[:100], int(v.get("port") or 8099)
                if not name or name in [i["name"] for i in items]:
                    raise ValueError("у каждого vMix должно быть своё непустое название")
                if not 1 <= port <= 65535:
                    raise ValueError("порт vMix должен быть от 1 до 65535")
                if v.get("was") and v["was"] != name:
                    vm_ren[v["was"]] = name
                items.append({"name": name, "enabled": bool(v.get("enabled")), "host": host, "port": port})
            new["vmix"] = items
        outs = out_ren = pre_ren = None
        if "midi_outs" in m:
            outs, out_ren, pre_ren = clean_outs(m["midi_outs"])
            new["midi_outs"] = outs
        if "midi_btn" in m:
            new["midi_btn"] = clean_midi_btn(m["midi_btn"], new.get("midi_outs", st["midi_outs"]))
        if "midi_input" in m:
            midi_in_cfg = clean_midi_input(m["midi_input"])
            if midi_in_cfg["feedback_enabled"] and midi_in_cfg["feedback_port"] not in MidiOut.ports():
                raise ValueError("выберите доступный физический MIDI-порт для обратной связи")
            new["midi_input"] = midi_in_cfg
        if "autostart" in m:
            await run_blocking(shell.autostart_set, bool(m["autostart"]))
        st.update(new)
        if "midi_input" in new:
            app["midi_feedback_out"].open(new["midi_input"]["feedback_port"] if new["midi_input"]["feedback_enabled"] else "")
        if "midi_input" in new:
            app["midi_learn"] = None
            app["show"].midi_input.configure(new["midi_input"]["port"] if new["midi_input"]["enabled"] else "")
        if "midi_outs" in new and not st.get("midi_btn") is None:      # выход или пресет могли переименовать или удалить
            try:
                st["midi_btn"] = clean_midi_btn(st["midi_btn"], st["midi_outs"])
            except ValueError:
                st["midi_btn"] = None
        app["show"].midi_btn = st.get("midi_btn")
        shell.save_settings(st)
        if "midi_btn" in new or "midi_outs" in new:
            await broadcast(app, force=True)
        if "artnet" in new:
            a = st["artnet"]
            app["show"].artnet.configure(a["enabled"], a["url"], a["password"])
            await run_blocking(app["show"].artnet.wait_poll)
            await broadcast(app, force=True)
        if "vmix" in new:
            app["show"].vmix.configure(new["vmix"])
            if vm_ren:
                await run_blocking(app["show"].rename_vmix, vm_ren)
            await run_blocking(app["show"].vmix.wait_poll)         # статус связи в ответе уже по новым настройкам
            await broadcast(app, force=True)
        if outs is not None:
            shell.save_presets({o["name"]: o["presets"] for o in outs})
        if outs is not None:
            if out_ren or pre_ren:
                await run_blocking(app["show"].rename_midi, out_ren, pre_ren)
            await run_blocking(app["show"].midi.configure, outs)
            await broadcast(app, force=True)
        return web.json_response(settings_payload(app))
    except Exception as e:
        return web.json_response({**settings_payload(app), "ok": False, "error": str(e) or type(e).__name__})


async def midi_test(request):
    """Тестовое сообщение в выход: по умолчанию нота 60 на канале 1 (удобно для MIDI-обучения в Sunlite Suite 2),
    или переданное сообщение spec (так проверяются пресеты прямо в настройках)."""
    app = request.app
    hub = app["show"].midi
    try:
        d = await request.json()
        spec = clean_preset({**(d.get("spec") or {"msg": "note", "channel": 1, "note": 60, "value": 100, "hold": 0.2}), "name": "тест"}, d.get("name", ""))
        await run_blocking(hub.play, d.get("name", ""), spec)
        return web.json_response(settings_payload(app))
    except Exception as e:
        return web.json_response({**settings_payload(app), "ok": False, "error": str(e) or type(e).__name__})


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def idle_audio(engine):
    """Без звуковой карты: гоняем микшер в реальном времени, чтобы позиции и фейды шли как обычно."""
    def loop():
        block, t = 1024, time.perf_counter()
        while True:
            engine.render(block)
            t += block / engine.rate
            time.sleep(max(0, t - time.perf_counter()))
    threading.Thread(target=loop, daemon=True).start()


class Web:
    """aiohttp в отдельном потоке со своим циклом событий: главный поток отдан под иконку в трее."""

    def __init__(self, app):
        self.app, self.loop, self.runner, self.site = app, None, None, None
        self.host, self.port, self.error = "127.0.0.1", 0, None

    async def _open(self, host, port):
        if self.runner is None:
            self.runner = web.AppRunner(self.app, access_log=None)
            await self.runner.setup()
        err = None
        for p in [port] + list(range(port + 1, port + 11)) + [0]:    # порт занят: пробуем соседние, потом любой
            try:
                site = web.TCPSite(self.runner, host, p)
                await site.start()
                self.site, self.host, self.error = site, host, None
                self.port = self.runner.addresses[0][1]
                return
            except OSError as e:
                err = e
        self.error = err

    def start(self, host, port):
        self.loop, ready = asyncio.new_event_loop(), threading.Event()

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._open(host, port))
            ready.set()
            if self.error is None:
                self.loop.run_forever()
        threading.Thread(target=run, daemon=True, name="web").start()
        ready.wait()
        return self.error

    def rebind(self, host):
        """Переключить «только этот компьютер» / «вся сеть» без перезапуска. Возвращает текст ошибки или ""."""
        async def go():
            old, port = self.site, self.port
            await old.stop()
            await self._open(host, port)
            if self.error is not None:               # не вышло: возвращаем как было
                err, self.error = self.error, None
                await self._open(self.host, port)
                return str(err)
            return ""
        try:
            return asyncio.run_coroutine_threadsafe(go(), self.loop).result(15)
        except Exception as e:
            return str(e)


class Shell:
    """Всё, что нужно трею: адреса, статус, переключатель LAN."""

    def __init__(self, show, engine, web_srv, settings):
        self.show, self.engine, self.web, self.settings = show, engine, web_srv, settings
        self.restart_requested = False

    def reconnect_audio(self):
        threading.Thread(target=lambda: getattr(self.engine, "_started", False) and self.engine.reopen(), daemon=True).start()

    @property
    def project_dir(self):
        return self.show.dir

    @property
    def is_lan(self):
        return self.web.host == "0.0.0.0"

    def open_ui(self):
        webbrowser.open(f"http://127.0.0.1:{self.web.port}")

    def urls(self):
        return [f"http://{ip}:{self.web.port}" for ip in local_ips()] or [f"порт {self.web.port}"]

    def set_lan(self, on):
        err = self.web.rebind("0.0.0.0" if on else "127.0.0.1")
        if not err:
            self.settings["lan"] = on
            shell.save_settings(self.settings)
        return err

    def status(self):
        n = len(self.engine.status())
        err = self.show.last_error or self.engine.last_error
        if err:
            return "bad", f"{shell.TITLE}: {err}"
        if n:
            return "play", f"{shell.TITLE} «{self.show.name}»: играет {n}"
        return "idle", f"{shell.TITLE} «{self.show.name}»: готов"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--lan", action="store_true")
    ap.add_argument("--device", default=None)
    ap.add_argument("--blocksize", type=int, default=None)
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-tray", action="store_true")
    args = ap.parse_args()

    if shell.FROZEN or sys.stdout is None:        # у оконного .exe нет консоли: пишем в лог-файл
        sys.stdout = sys.stderr = open(os.path.join(shell.data_dir(), "showcontrol.log"), "w", buffering=1, encoding="utf-8")
    port_box = [0]
    if shell.single_instance(lambda: port_box[0]) is None:      # уже запущена: открыли её пульт и выходим
        return
    shell.autostart_refresh()

    st = shell.load_settings()
    port = args.port or st["port"]
    lan = args.lan or st["lan"]
    project = args.project or st["project"] or shell.default_project()
    device = args.device if args.device is not None else st["device"]
    blocksize = args.blocksize or st["blocksize"]
    os.makedirs(os.path.dirname(os.path.abspath(project)), exist_ok=True)

    if args.no_audio:
        engine = Engine(samplerate=48000)
        idle_audio(engine)
    else:
        engine = Engine(device=device, blocksize=blocksize)
        try:
            engine.start()
        except Exception as e:                    # нет звуковой карты / устройство занято: пульт всё равно поднимаем
            print("Аудио не запустилось:", repr(e))
            idle_audio(engine)
            engine.last_error = f"аудио не запущено: {e}"
    show = Show(engine, project)
    if st.get("midi_port") and not st.get("midi_outs"):          # настройка прошлой версии: один порт -> выход «MIDI»
        st["midi_outs"] = [{"name": "MIDI", "port": st["midi_port"]}]
    st.pop("midi_port", None)
    pres = shell.load_presets()
    if pres is None:                                              # файла ещё нет: в прошлой версии пресеты лежали в settings.json
        pres = {o["name"]: o.get("presets", []) for o in st["midi_outs"]}
        if any(pres.values()):
            shell.save_presets(pres)
    for o in st["midi_outs"]:
        o["presets"] = pres.get(o["name"], [])
    show.midi = MidiHub()
    show.vmix = VmixHub()
    old = st.get("vmix") or []
    if isinstance(old, dict):                    # прежние настройки с одним vMix
        old = [{"name": "vMix", **old}]
    st["vmix"] = [{"enabled": False, "host": "127.0.0.1", **v, "port": 8099 if v.get("port") in (None, 8088) else v["port"]}
                  for v in old]
    show.vmix.configure(st["vmix"])
    artnet_cfg = {"enabled": False, "url": "http://127.0.0.1:8080", "password": "", **(st.get("artnet") or {})}
    st["artnet"] = artnet_cfg
    show.artnet = ArtNetClient()
    show.artnet.configure(artnet_cfg["enabled"], artnet_cfg["url"], artnet_cfg["password"])
    mi_raw = st.get("midi_input") if isinstance(st.get("midi_input"), dict) else {}
    if mi_raw.get("feedback_out") and not mi_raw.get("feedback_port"):
        legacy = next((o for o in st.get("midi_outs", []) if o.get("name") == mi_raw["feedback_out"]), None)
        if legacy:
            mi_raw["feedback_port"] = legacy.get("port", "")
    st["midi_input"] = clean_midi_input(mi_raw)
    show.midi_btn = st.get("midi_btn")
    show.midi.configure(st["midi_outs"])                          # порт, которого ещё нет (loopMIDI не запущен), откроется при первой отправке
    show.start()
    print(f"Проект «{show.name}»: {len(show.cues)} кью, аудио {engine.rate} Гц")
    show.preload_all()

    app = web.Application(client_max_size=1 << 30)
    holder = {"boot": {"port": port, "lan": lan, "device": device, "blocksize": blocksize}}
    app.update(show=show, clients=set(), cache={"last": ""}, settings=st, holder=holder,
               access=access.Access(st, local_ips, lambda: shell.save_settings(st)))
    app["stopwatch"] = {"elapsed": 0.0, "started": None}
    app["midi_script_moves"] = queue.Queue()
    app["local_script_client"] = None

    app["midi_learn"] = None
    app["midi_action_event"] = threading.Event()
    app["midi_feedback"] = MidiFeedback()
    app["midi_feedback_out"] = MidiOut()
    if st["midi_input"]["feedback_enabled"] and st["midi_input"]["feedback_port"]:
        try:
            app["midi_feedback_out"].open(st["midi_input"]["feedback_port"])
        except Exception as exc:
            app["midi_feedback"].error = str(exc)
    show.midi_input = MidiInput(lambda status, d1, d2: midi_input_message(app, status, d1, d2))
    show.midi_input.configure(st["midi_input"]["port"] if st["midi_input"]["enabled"] else "")
    page = lambda name: (lambda r: web.FileResponse(os.path.join(STATIC, name)))

    G = guard
    app.router.add_get("/", G("view", page=True)(page("index.html")))          # без права: страница входа
    app.router.add_get("/login", page("login.html"))
    app.router.add_get("/api/whoami", whoami)
    app.router.add_post("/api/login", login_post)
    app.router.add_post("/api/logout", logout_post)
    app.router.add_get("/ws", ws_handler)                                       # роль проверяется внутри, на каждую команду
    app.router.add_post("/upload", G("edit")(upload))
    app.router.add_get("/api/waveform/file", G("edit")(waveform_file))
    app.router.add_get("/api/script", G("view")(script_get))
    app.router.add_post("/api/script", G("edit")(script_post))
    app.router.add_post("/api/script/file", G("edit")(script_read))
    app.router.add_post("/api/script/paste", G("edit")(script_paste))
    app.router.add_get("/shows", G("edit")(shows_get))
    app.router.add_post("/shows", G("edit")(shows_post))
    app.router.add_get("/export", G("edit")(export_show))
    app.router.add_post("/import", G("edit")(import_show))
    app.router.add_get("/settings", G("full", page=True)(page("settings.html")))
    app.router.add_get("/api/settings", G("full")(settings_get))
    app.router.add_post("/api/settings", G("full")(settings_post))
    app.router.add_post("/api/midi/test", G("full")(midi_test))
    app.router.add_post("/api/midi/learn", G("full")(midi_learn_post))
    app.router.add_post("/api/midi/learn/cancel", G("full")(midi_learn_cancel))
    app.router.add_post("/api/audio/reconnect", G("full")(audio_reconnect))
    app.router.add_post("/api/restart", G("full")(restart_post))
    app.router.add_static("/static", STATIC)

    async def on_start(a):
        a["lib_lock"] = asyncio.Lock()           # создаётся уже в цикле веб-потока
        a["task"] = asyncio.create_task(broadcaster(a))

    async def on_stop(a):
        a["task"].cancel()
        a["show"].midi_input.close()
        a["midi_feedback_out"].close()
        engine.close()
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)

    srv = Web(app)
    err = srv.start("0.0.0.0" if lan else "127.0.0.1", port)
    if err is not None:
        raise SystemExit(f"Не удалось открыть порт веб-пульта ({err}). Проверьте антивирус и брандмауэр.")
    holder["web"] = srv
    port_box[0] = srv.port
    print(f"Пульт: http://127.0.0.1:{srv.port}")
    if lan:
        for ip in local_ips():
            print(f"       http://{ip}:{srv.port}   (с планшета)")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{srv.port}")).start()

    sh = Shell(show, engine, srv, st)
    stop_evt = threading.Event()

    def request_restart():
        sh.restart_requested = True
        stop_evt.set()
        shell.stop_tray()
    holder["restart"] = request_restart
    tray = not args.no_tray
    if tray:
        try:
            import pystray, PIL   # noqa: F401
        except ImportError:
            print("pystray/pillow не установлены: иконки в трее не будет")
            tray = False
    try:
        if tray:
            shell.run_tray(sh)                    # блокирует до «Выход»
        else:
            stop_evt.wait()                       # сервер живёт в своём потоке; Ctrl+C — выход
    except KeyboardInterrupt:
        pass
    try:
        show.save()
    except Exception:
        pass
    show.midi.close()
    engine.close()
    if sh.restart_requested:                      # «Перезапустить» в трее: новая копия стартует после выхода этой
        shell.spawn_restart()
    os._exit(0)                                   # «Выход»: гасим все потоки


if __name__ == "__main__":
    main()
