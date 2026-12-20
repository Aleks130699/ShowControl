"""Оболочка приложения для Windows: пути (скрипт / .exe), настройки, автозапуск, один экземпляр, иконка в трее.

Ядро (server.py, core.py, audio_engine.py) от неё не зависит; pystray и pillow нужны только для трея,
без них программа работает как раньше, просто без иконки.
"""
import json
import os
import socket
import sys
import threading
import time
import webbrowser

FROZEN = getattr(sys, "frozen", False)      # True, когда запущен собранный .exe
APP_NAME = "ShowControl"
TITLE = "Show Control"
LOCK_PORT = 47654                           # локальный порт: не даёт запустить вторую копию
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- пути
def resource(rel):
    """Файл, упакованный в .exe (static/...), либо лежащий рядом со скриптом."""
    base = getattr(sys, "_MEIPASS", HERE) if FROZEN else HERE
    return os.path.join(base, rel)


def data_dir():
    """Настройки и лог. Скрипт: рядом с ним. .exe: %APPDATA%\\ShowControl."""
    if not FROZEN:
        return HERE
    d = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def default_project():
    """Проект по умолчанию. Скрипт: show/show.json в текущей папке. .exe: Документы\\ShowControl\\show\\show.json
    (там же лежит папка media со звуком, так её проще найти и копировать)."""
    if not FROZEN:
        return os.path.join("show", "show.json")
    return os.path.join(os.path.expanduser("~"), "Documents", APP_NAME, "show", "show.json")


def open_folder(path):
    if os.name == "nt":
        os.makedirs(path, exist_ok=True)
        os.startfile(path)


# ---------------------------------------------------------------- настройки (settings.json)
SETTINGS_PATH = os.path.join(data_dir(), "settings.json")
DEFAULTS = {"port": 8090, "lan": False, "project": None, "device": None, "blocksize": 1024, "midi_outs": [], "vmix": {"enabled": False, "host": "127.0.0.1", "port": 8088}, "artnet": {"enabled": False, "url": "http://127.0.0.1:8080", "password": ""}}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    # пресеты MIDI живут в своём файле (midi_presets.json): в settings.json их не дублируем
    s = {**s, "midi_outs": [{k: v for k, v in o.items() if k != "presets"} for o in s.get("midi_outs", [])]}
    try:
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SETTINGS_PATH)
    except OSError as e:
        print("Не удалось сохранить настройки:", e)


# ---------------------------------------------------------------- пресеты MIDI (midi_presets.json)
# Отдельный файл: его можно скопировать на другой компьютер, не трогая порты и прочие настройки этой машины.
# Формат тот же, что у кнопок «Экспорт» / «Импорт» на странице настроек.
PRESETS_PATH = os.path.join(data_dir(), "midi_presets.json")
PRESETS_FORMAT = "showcontrol-midi-presets"


def load_presets():
    """{имя выхода: [пресеты]}; None, если файла нет или он не читается (нечитаемый откладывается в .bad)."""
    try:
        with open(PRESETS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("format") != PRESETS_FORMAT or not isinstance(d.get("outputs"), dict):
            raise ValueError("это не файл пресетов")
        return {str(k): list(v) for k, v in d["outputs"].items()}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError) as e:
        print("midi_presets.json не прочитан:", e)
        try:
            os.replace(PRESETS_PATH, PRESETS_PATH + ".bad")
        except OSError:
            pass
        return None


def save_presets(by_out):
    try:
        tmp = PRESETS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"format": PRESETS_FORMAT, "version": 1, "outputs": by_out}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PRESETS_PATH)
    except OSError as e:
        print("Не удалось сохранить пресеты:", e)


# ---------------------------------------------------------------- автозапуск (реестр, текущий пользователь)
def autostart_cmd():
    """Команда автозапуска. --no-browser: при входе в Windows браузер не открываем, пульт живёт в трее."""
    if FROZEN:
        return f'"{sys.executable}" --no-browser'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe"       # без окна консоли
    return f'"{exe}" "{os.path.join(HERE, "server.py")}" --no-browser'


def autostart_get():
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def autostart_set(on):
    if os.name != "nt":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


def autostart_refresh():
    """Автозапуск включён, но .exe переместили: обновляем путь в реестре."""
    if os.name == "nt" and autostart_get():
        autostart_set(True)


# ---------------------------------------------------------------- один экземпляр
def restart_cmd():
    """Команда, которой запускается новая копия при «Перезапустить» (с теми же ключами, но без открытия браузера)."""
    args = [a for a in sys.argv[1:] if a != "--no-browser"] + ["--no-browser"]
    return ([sys.executable] if FROZEN else [sys.executable, os.path.join(HERE, "server.py")]) + args


def spawn_restart():
    """Запустить новую копию отдельным процессом; старая после этого сразу завершается."""
    import subprocess
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    env = {k: v for k, v in os.environ.items()
           if k != "_MEIPASS2" and not k.startswith("_PYI_")}      # иначе новая копия .exe полезет во временную папку старой, а её удалят при выходе
    env.update(SHOWCONTROL_RESTART="1", PYINSTALLER_RESET_ENVIRONMENT="1")   # onefile: новая копия распаковывается заново
    cwd = os.path.dirname(sys.executable) if FROZEN else HERE      # не во временной папке старой копии: её удаляют при выходе
    subprocess.Popen(restart_cmd(), env=env, close_fds=True, cwd=cwd, **kw)


def single_instance(get_port):
    """Возвращает сокет-замок или None, если уже запущена другая копия (тогда открываем её пульт в браузере).
    get_port() вызывается позже и отдаёт порт веб-пульта запущенной копии."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        for attempt in range(20 if os.environ.get("SHOWCONTROL_RESTART") else 1):   # после перезапуска старая копия ещё может держать замок
            try:
                s.bind(("127.0.0.1", LOCK_PORT))
                break
            except OSError:
                if attempt == 19 or not os.environ.get("SHOWCONTROL_RESTART"):
                    raise
                time.sleep(0.25)
        s.listen(2)
    except OSError:
        try:
            c = socket.create_connection(("127.0.0.1", LOCK_PORT), 2)
            port = c.recv(16).decode().strip()
            c.close()
            if port.isdigit():
                webbrowser.open(f"http://127.0.0.1:{port}")
        except OSError:
            pass
        return None

    def serve():
        while True:
            try:
                c, _ = s.accept()
                c.sendall(str(get_port()).encode())
                c.close()
            except OSError:
                break
    threading.Thread(target=serve, daemon=True, name="single-instance").start()
    return s


# ---------------------------------------------------------------- иконка
COLORS = {"idle": (240, 178, 50), "play": (71, 194, 115), "bad": (229, 100, 90), "off": (138, 151, 163)}
DARK = (20, 24, 29, 255)


def make_icon(kind="idle", size=64):
    """Круг с треугольником «play». Цвет: жёлтый — готов, зелёный — что-то играет, красный — ошибка."""
    from PIL import Image, ImageDraw
    k = size / 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4 * k, 4 * k, 60 * k, 60 * k), fill=COLORS[kind] + (255,), outline=DARK, width=max(1, round(3 * k)))
    d.polygon([(25 * k, 18 * k), (25 * k, 46 * k), (47 * k, 32 * k)], fill=DARK)
    return img


# ---------------------------------------------------------------- трей
_tray = [None]


def stop_tray():
    """Остановить иконку в трее из другого потока (run_tray вернётся)."""
    try:
        if _tray[0] is not None:
            _tray[0].stop()
    except Exception:
        pass


def run_tray(app):
    """Блокирует поток до «Выход». app — объект с полями/методами:
    open_ui(), is_lan, set_lan(on) -> текст ошибки или "", project_dir, status() -> (kind, tooltip)."""
    import pystray

    def open_ui(icon=None, item=None):
        app.open_ui()

    def toggle_lan(icon, item):
        on = not app.is_lan
        err = app.set_lan(on)
        try:
            if err:
                icon.notify(err, TITLE)
            elif on:
                icon.notify("Пульт доступен с других устройств: " + ", ".join(app.urls()), TITLE)
            else:
                icon.notify("Пульт доступен только на этом компьютере", TITLE)
        except Exception:
            pass

    def toggle_autostart(icon, item):
        autostart_set(not autostart_get())

    def quit_app(icon, item):
        icon.stop()

    def restart_app(icon, item):
        app.restart_requested = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Открыть пульт", open_ui, default=True),
        pystray.MenuItem("Запускать вместе с Windows", toggle_autostart, checked=lambda item: autostart_get(),
                         visible=os.name == "nt"),
        pystray.MenuItem("Доступ с других устройств", toggle_lan, checked=lambda item: app.is_lan),
        pystray.MenuItem("Папка проекта", lambda icon, item: open_folder(app.project_dir), visible=os.name == "nt"),
        pystray.MenuItem("Папка настроек и лога", lambda icon, item: open_folder(data_dir()), visible=os.name == "nt"),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Переподключить звук", lambda icon, item: app.reconnect_audio()),
        pystray.MenuItem("Перезапустить", restart_app),
        pystray.MenuItem("Выход", quit_app))
    icon = pystray.Icon(APP_NAME, make_icon("off"), TITLE, menu)
    _tray[0] = icon

    def status_loop():
        last = None
        while True:
            time.sleep(1)
            try:
                st = app.status()
                if st != last:
                    last = st
                    icon.icon, icon.title = make_icon(st[0]), st[1][:120]
            except Exception:
                pass
    threading.Thread(target=status_loop, daemon=True, name="tray-status").start()
    icon.run()       # блокирует до «Выход»
