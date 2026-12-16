"""Библиотека шоу: у каждого шоу своя папка  <корень>/<папка>/show.json  и  media/ рядом. Корень это родитель папки
текущего шоу. Экспорт/импорт: zip с show.json и всеми используемыми файлами. Про веб и звук ничего не знает."""
import json
import os
import re
import shutil
import tempfile
import time
import zipfile

FILE = "show.json"
TRASH = ".trash"
MAX_IMPORT = 8 << 30                       # предел распакованного размера при импорте, байт
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def slug(name):
    """Имя папки из названия шоу: без символов, запрещённых в Windows."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .")[:60].strip(" .")
    if not s or s.upper() in RESERVED:
        s = "_" + s if s else "show"
    return s


def unique_dir(root, name):
    base = slug(name)
    path, n = os.path.join(root, base), 2
    while os.path.exists(path):
        path, n = os.path.join(root, f"{base} {n}"), n + 1
    return path


def _read(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or not isinstance(d.get("cues", []), list):
        raise ValueError("это не файл шоу")
    return d


def _write(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def resolve(root, show_id):
    """Папка шоу по идентификатору (имени папки). Защита от выхода за корень."""
    if not show_id or show_id != os.path.basename(show_id) or show_id.startswith("."):
        raise ValueError("неверное шоу")
    d = os.path.join(root, show_id)
    if not os.path.isfile(os.path.join(d, FILE)):
        raise ValueError("шоу не найдено")
    return d


def list_shows(root):
    out = []
    for name in sorted(os.listdir(root), key=str.lower) if os.path.isdir(root) else []:
        f = os.path.join(root, name, FILE)
        if name.startswith(".") or not os.path.isfile(f):
            continue
        item = {"id": name, "name": name, "cues": 0, "mtime": os.path.getmtime(f), "broken": False}
        try:
            d = _read(f)
            item.update(name=d.get("name") or name, cues=len(d.get("cues", [])))
        except (OSError, ValueError):
            item["broken"] = True
        out.append(item)
    return out


def title(show_dir):
    try:
        return _read(os.path.join(show_dir, FILE)).get("name") or os.path.basename(show_dir)
    except (OSError, ValueError):
        return os.path.basename(show_dir)


def create(root, name):
    d = unique_dir(root, name)
    os.makedirs(os.path.join(d, "media"))
    _write(os.path.join(d, FILE), {"name": name, "cues": []})
    return os.path.join(d, FILE)


def copy(src_dir, root, name):
    """«Сохранить как»: полная копия папки шоу (с media) под новым названием."""
    d = unique_dir(root, name)
    shutil.copytree(src_dir, d, ignore=shutil.ignore_patterns("*.tmp"))
    f = os.path.join(d, FILE)
    data = _read(f)
    data["name"] = name
    _write(f, data)
    os.makedirs(os.path.join(d, "media"), exist_ok=True)
    return f


def rename(show_dir, name):
    f = os.path.join(show_dir, FILE)
    data = _read(f)
    data["name"] = name
    _write(f, data)


def trash(root, show_id):
    """Удаление в корзину <корень>/.trash (папку можно вернуть руками)."""
    d = resolve(root, show_id)
    t = os.path.join(root, TRASH)
    os.makedirs(t, exist_ok=True)
    dst = os.path.join(t, f"{show_id}_{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.move(d, dst)
    return dst


def _files(cues, acc):
    for c in cues:
        if isinstance(c, dict):
            if c.get("file"):
                acc.add(str(c["file"]))
            for key in ("subs", "children"):
                _files(c.get(key) or [], acc)
    return acc


def _inside(base, path):
    base, path = os.path.realpath(base), os.path.realpath(path)
    return path == base or path.startswith(base + os.sep)


def export(show_dir, out_path):
    """zip: show.json + только реально используемые файлы (пути внутри архива те же, что в кью). Возвращает число файлов."""
    data = _read(os.path.join(show_dir, FILE))
    n = 0
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        z.writestr(FILE, json.dumps(data, ensure_ascii=False, indent=1))
        for rel in sorted(_files(data.get("cues", []), set())):
            p = os.path.join(show_dir, rel)
            if os.path.isfile(p) and _inside(show_dir, p):
                z.write(p, rel.replace("\\", "/"))
                n += 1
    return n


def _safe_rel(name):
    """Путь внутри архива -> безопасный относительный путь или None."""
    n = name.replace("\\", "/")
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if not parts or n.startswith("/") or ".." in parts or ":" in parts[0] or "__MACOSX" in parts:
        return None
    return "/".join(parts)


def import_file(path, root):
    """Импорт из zip (show.json + файлы) либо из голого .json. Создаёт новую папку, существующие шоу не трогает.
    Возвращает (путь к show.json, название). Ошибки: ValueError с понятным текстом."""
    if not zipfile.is_zipfile(path):
        try:
            data = _read(path)
        except (OSError, ValueError):
            raise ValueError("нужен zip-архив шоу или файл show.json")
        name = data.get("name") or "Импорт"
        d = unique_dir(root, name)
        os.makedirs(os.path.join(d, "media"))
        _write(os.path.join(d, FILE), data)
        return os.path.join(d, FILE), name
    with zipfile.ZipFile(path) as z:
        items = {}
        for i in z.infolist():
            rel = _safe_rel(i.filename)
            if rel and not i.is_dir():
                items[rel] = i
        heads = sorted((r for r in items if r.split("/")[-1] == FILE and r.count("/") <= 1), key=lambda r: r.count("/"))
        if not heads:
            raise ValueError("в архиве нет show.json")
        prefix = heads[0][:-len(FILE)]                     # "" либо "Папка/" (если архив сделан архиватором из папки)
        if sum(i.file_size for r, i in items.items() if r.startswith(prefix)) > MAX_IMPORT:
            raise ValueError("архив слишком большой")
        try:
            data = json.loads(z.read(items[prefix + FILE]).decode("utf-8-sig"))
            if not isinstance(data, dict) or not isinstance(data.get("cues", []), list):
                raise ValueError
        except ValueError:
            raise ValueError("show.json в архиве повреждён")
        name = data.get("name") or "Импорт"
        d = unique_dir(root, name)
        os.makedirs(d)
        try:
            for rel, info in items.items():
                if not rel.startswith(prefix) or rel == prefix + FILE:
                    continue
                dst = os.path.join(d, *rel[len(prefix):].split("/"))
                if not _inside(d, dst):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with z.open(info) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
            os.makedirs(os.path.join(d, "media"), exist_ok=True)
            _scrub(data.get("cues", []), d)
            _write(os.path.join(d, FILE), data)
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
    return os.path.join(d, FILE), name


def _scrub(cues, base):
    """Пути к файлам в чужом проекте не должны выводить за папку шоу."""
    for c in cues:
        if isinstance(c, dict):
            f = c.get("file")
            if f and (not isinstance(f, str) or os.path.isabs(f) or not _inside(base, os.path.join(base, f))):
                c["file"] = ""
            for key in ("subs", "children"):
                _scrub(c.get(key) or [], base)


def temp_file(dir_, suffix=".zip"):
    fd, p = tempfile.mkstemp(suffix=suffix, dir=dir_)
    os.close(fd)
    return p
