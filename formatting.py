"""Оформление сценария. Хранится отдельно от текста, чтобы метки и якоря работали с чистыми буквами.

fmt = {"spans": [[start, end, {"b":1, "i":1, "u":1, "s":1, "c":"#rrggbb", "h":"#rrggbb"}]],
       "paras": {"номер строки": {"ind": отступ в em, "first": красная строка в em, "align": ..., "num": "1."}}}

Источники: документ Word (.docx) и HTML из буфера обмена (Google Docs, Word). Номера пунктов не входят в текст:
это подпись перед строкой.
"""
import difflib
import io
import re
import unicodedata
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
ALIGN = {"center": "center", "right": "right", "end": "right", "both": "justify", "justify": "justify"}
HIGHLIGHT = {"yellow": "#ffff00", "green": "#00ff00", "cyan": "#00ffff", "magenta": "#ff00ff", "blue": "#0000ff",
             "red": "#ff0000", "darkBlue": "#000080", "darkCyan": "#008080", "darkGreen": "#008000",
             "darkMagenta": "#800080", "darkRed": "#800000", "darkYellow": "#808000", "darkGray": "#808080",
             "lightGray": "#c0c0c0", "black": "#000000"}
NAMED = {"red": "#ff0000", "blue": "#0000ff", "green": "#008000", "yellow": "#ffff00", "black": "#000000",
         "white": "#ffffff", "gray": "#808080", "grey": "#808080", "orange": "#ffa500", "purple": "#800080",
         "fuchsia": "#ff00ff", "aqua": "#00ffff", "lime": "#00ff00", "navy": "#000080", "maroon": "#800000",
         "windowtext": "#000000"}
HEX = re.compile(r"#[0-9a-f]{6}")


def empty():
    return {"spans": [], "paras": {}}


def color(value):
    """CSS / Word цвет -> "#rrggbb" или None."""
    v = str(value or "").strip().lower()
    if v in NAMED:
        return NAMED[v]
    if re.fullmatch(r"[0-9a-f]{6}", v):
        v = "#" + v
    if re.fullmatch(r"#[0-9a-f]{3}", v):
        v = "#" + "".join(c * 2 for c in v[1:])
    m = re.match(r"rgba?\(\s*(\d+)\D+(\d+)\D+(\d+)(?:[^\d.]+([\d.]+))?", v)
    if m:
        if m.group(4) is not None and float(m.group(4) or 0) == 0:
            return None
        v = "#%02x%02x%02x" % tuple(min(255, int(x)) for x in m.groups()[:3])
    return v if HEX.fullmatch(v) else None


def _style(st):
    """Только известные свойства; обычный чёрный текст и белый фон документа не считаются оформлением."""
    out = {k: 1 for k in ("b", "i", "u", "s") if st.get(k)}
    c, h = color(st.get("c")), color(st.get("h"))
    if c and not (max(int(c[i:i + 2], 16) for i in (1, 3, 5)) < 60 and not h):
        out["c"] = c
    if h and min(int(h[i:i + 2], 16) for i in (1, 3, 5)) < 245:
        out["h"] = h
    return out


def _para(p):
    out = {}
    for key, lo, hi in (("ind", 0, 20), ("first", -10, 10)):
        try:
            v = round(max(lo, min(hi, float(p.get(key) or 0))), 2)
        except (TypeError, ValueError):
            v = 0
        if v:
            out[key] = v
    if p.get("align") in ("center", "right", "justify"):
        out["align"] = p["align"]
    num = str(p.get("num") or "").strip()[:12]
    if num:
        out["num"] = num
    return out


def _spans(styles):
    """Список стилей по символам -> отрезки."""
    out, i = [], 0
    while i < len(styles):
        j = i + 1
        while j < len(styles) and styles[j] == styles[i]:
            j += 1
        if styles[i]:
            out.append([i, j, dict(styles[i])])
        i = j
    return out


def _chars(fmt, n):
    styles = [{}] * n
    for a, b, st in fmt["spans"]:
        for i in range(a, min(b, n)):
            styles[i] = st
    return styles


def clean(fmt, length):
    """Проверить оформление, пришедшее от пульта или из show.json: в разметку страницы попадает только это."""
    out = empty()
    if not isinstance(fmt, dict):
        return out
    for item in fmt.get("spans") or []:
        try:
            a, b, st = int(item[0]), int(item[1]), _style(item[2])
        except (TypeError, ValueError, IndexError, AttributeError):
            continue
        if 0 <= a < b <= length and st:
            out["spans"].append([a, b, st])
    for k, p in (fmt.get("paras") or {}).items():
        if str(k).isdigit() and isinstance(p, dict) and _para(p):
            out["paras"][str(int(k))] = _para(p)
    return out


class _Builder:
    def __init__(self):
        self.lines = []                       # [(куски [(текст, стиль)], свойства абзаца)]
        self.runs, self.para = [], {}

    def add(self, text, style):
        if text:
            self.runs.append((unicodedata.normalize("NFC", text), _style(style)))

    def flush(self):
        self.lines.append((self.runs, _para(self.para)))
        self.runs = []
        self.para = {k: v for k, v in self.para.items() if k != "num"}      # номер только у первой строки абзаца

    def result(self):
        lines = self.lines
        while lines and not any(t.strip() for t, _ in lines[-1][0]) and not lines[-1][1].get("num"):
            lines.pop()
        while lines and not any(t.strip() for t, _ in lines[0][0]) and not lines[0][1].get("num"):
            lines.pop(0)
        text, styles, paras = [], [], {}
        for n, (runs, para) in enumerate(lines):
            if n:
                text.append("\n")
                styles.append({})
            for t, st in runs:
                text.append(t)
                styles += [st] * len(t)
            if para:
                paras[str(n)] = para
        return "".join(text), {"spans": _spans(styles), "paras": paras}


# ---------------------------------------------------------------- номера пунктов
def _roman(n):
    out = ""
    for v, s in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
                 (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out, n = out + s, n - v
    return out


def number(n, kind):
    kind = (kind or "decimal").replace("-", "").lower()
    if kind in ("lowerletter", "loweralpha", "lowerlatin", "a"):
        return chr(ord("a") + (n - 1) % 26) * ((n - 1) // 26 + 1)
    if kind in ("upperletter", "upperalpha", "upperlatin"):
        return number(n, "lowerletter").upper()
    if kind == "lowerroman":
        return _roman(n)
    if kind == "upperroman":
        return _roman(n).upper()
    if kind.startswith("russian"):
        abc = "абвгдежзиклмнопрстуфхцчшщэюя"
        s = abc[(n - 1) % len(abc)]
        return s.upper() if kind == "russianupper" else s
    if kind == "decimalzero":
        return f"{n:02d}"
    return str(n)


# ---------------------------------------------------------------- Word (.docx)
def _xml(z, name):
    try:
        if z.getinfo(name).file_size > 50_000_000:
            raise ValueError("документ слишком большой")
    except KeyError:
        return None
    return ElementTree.fromstring(z.read(name))


def _val(el, name):
    x = el.find(W + name) if el is not None else None
    return None if x is None else x.get(W + "val", "")


def _rpr(el):
    st = {}
    if el is None:
        return st
    for tag, key in (("b", "b"), ("i", "i"), ("strike", "s"), ("u", "u")):
        v = _val(el, tag)
        if v is not None:
            st[key] = v not in ("0", "false", "off", "none")
    c = _val(el, "color")
    if c is not None:
        st["c"] = None if c == "auto" else c
    hl = _val(el, "highlight")
    shd = el.find(W + "shd")
    if hl and hl != "none":
        st["h"] = HIGHLIGHT.get(hl)
    elif shd is not None and shd.get(W + "fill", "auto") != "auto":
        st["h"] = shd.get(W + "fill")
    return st


def _ppr(el):
    p = {}
    if el is None:
        return p
    jc = _val(el, "jc")
    if jc is not None:
        p["align"] = ALIGN.get(jc)
    ind = el.find(W + "ind")
    if ind is not None:
        def em(*names):
            for n in names:
                v = ind.get(W + n)
                if v is not None:
                    try:
                        return float(v) / 240          # 240 твипов = 12 пт
                    except ValueError:
                        pass
            return None
        left, hanging, first = em("left", "start"), em("hanging"), em("firstLine")
        if left is not None:
            p["ind"] = left
        if hanging is not None:
            p["first"] = -hanging
        elif first is not None:
            p["first"] = first
    num = el.find(W + "numPr")
    if num is not None:
        if _val(num, "numId") is not None:
            p["numId"] = _val(num, "numId")
        if _val(num, "ilvl") is not None:
            p["lvl"] = int(_val(num, "ilvl") or 0)
    return p


def _styles(root):
    raw = {}
    for s in root.findall(W + "style") if root is not None else []:
        raw[s.get(W + "styleId")] = (_val(s, "basedOn"), _ppr(s.find(W + "pPr")), _rpr(s.find(W + "rPr")),
                                     s.get(W + "default") in ("1", "true") and s.get(W + "type") == "paragraph")

    def resolve(sid, seen=()):
        if sid not in raw or sid in seen:
            return {}, {}
        base, p, r, _ = raw[sid]
        bp, br = resolve(base, (*seen, sid))
        return {**bp, **p}, {**br, **r}
    default = next((k for k, v in raw.items() if v[3]), None)
    return resolve, default


class _Numbering:
    def __init__(self, root):
        self.nums, self.abstract, self.count, self.started = {}, {}, {}, set()
        if root is None:
            return
        for a in root.findall(W + "abstractNum"):
            levels = {}
            for l in a.findall(W + "lvl"):
                levels[int(l.get(W + "ilvl", 0))] = (int(_val(l, "start") or 1), _val(l, "numFmt") or "decimal",
                                                     _val(l, "lvlText") or "", _ppr(l.find(W + "pPr")))
            self.abstract[a.get(W + "abstractNumId")] = levels
        for n in root.findall(W + "num"):
            over = {int(o.get(W + "ilvl", 0)): int(_val(o, "startOverride"))
                    for o in n.findall(W + "lvlOverride") if _val(o, "startOverride")}
            self.nums[n.get(W + "numId")] = (_val(n, "abstractNumId"), over)

    def next(self, num_id, lvl):
        """(подпись пункта, отступы уровня) или None."""
        if num_id not in self.nums:
            return None
        aid, over = self.nums[num_id]
        levels = self.abstract.get(aid) or {}
        if lvl not in levels:
            return None
        counts = self.count.setdefault(aid, {})
        if lvl in over and (num_id, lvl) not in self.started:
            counts.pop(lvl, None)
        self.started.add((num_id, lvl))
        start, kind, text, ppr = levels[lvl]
        counts[lvl] = counts[lvl] + 1 if lvl in counts else over.get(lvl, start)
        for deeper in [k for k in counts if k > lvl]:
            del counts[deeper]
        if kind == "bullet":
            label = text if text and text.isprintable() and not "\ue000" <= text[0] <= "\uf8ff" else "•"
        elif kind == "none":
            label = ""
        else:
            def sub(m):
                k = int(m.group(1)) - 1
                s, f = levels.get(k, (1, "decimal", "", {}))[:2]
                return number(counts.get(k, s), f)
            label = re.sub(r"%(\d)", sub, text)
        return label, ppr


def read_docx(data):
    """Байты .docx -> (текст, оформление)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            doc = _xml(z, "word/document.xml")
            if doc is None:
                raise KeyError
            resolve, default = _styles(_xml(z, "word/styles.xml"))
            numbering = _Numbering(_xml(z, "word/numbering.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
        raise ValueError("это не документ Word (.docx)")
    out = _Builder()

    def paragraphs(el):
        for child in el:
            if child.tag == FALLBACK:
                continue
            if child.tag == W + "p":
                yield child
            yield from paragraphs(child)

    def runs(el, base):
        for child in el:
            if child.tag in (W + "p", W + "pPr", W + "del", FALLBACK):
                continue
            if child.tag != W + "r":
                runs(child, base)
                continue
            rpr = child.find(W + "rPr")
            own = resolve(_val(rpr, "rStyle"))[1] if rpr is not None else {}
            style = {**base, **own, **_rpr(rpr)}
            for x in child:
                if x.tag == W + "t":
                    out.add(x.text or "", style)
                elif x.tag == W + "tab":
                    out.add("\t", style)
                elif x.tag in (W + "br", W + "cr"):
                    out.flush()
                elif x.tag != W + "rPr":
                    runs(x, base)

    for p in paragraphs(doc):
        ppr = p.find(W + "pPr")
        sp, sr = resolve(_val(ppr, "pStyle") or default)
        direct = _ppr(ppr)
        props = {**sp, **direct}
        hit = numbering.next(props.get("numId"), props.get("lvl", 0))
        if hit:                                    # отступы: стиль < список < сам абзац
            props = {**sp, **hit[1], **direct, "num": hit[0]}
        out.para = props
        runs(p, sr)
        out.flush()
    return out.result()


# ---------------------------------------------------------------- HTML из буфера обмена
def _css(s):
    return {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in (s or "").split(";")) if v}


def _em(v):
    m = re.match(r"\s*(-?[\d.]+)\s*(pt|px|em|in|cm|mm)?", v or "")
    if not m:
        return 0
    try:
        n = float(m.group(1))
    except ValueError:
        return 0
    return n * {"pt": 1 / 12, "px": 1 / 16, "em": 1, "in": 6, "cm": 2.36, "mm": .236, None: 0}[m.group(2)]


class _Html(HTMLParser):
    BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "ul", "ol", "blockquote", "pre"}
    VOID = {"br", "img", "meta", "link", "hr", "input", "col", "source", "wbr", "area", "base", "embed"}
    SKIP = {"head", "style", "script", "title", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = _Builder()
        self.stack = [("", {}, {}, False)]        # (тег, стиль букв, абзац, сохранять пробелы)
        self.lists = []                           # [следующий номер, вид]
        self.skip = 0
        self.cell = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skip += 1
            return
        if tag == "br":
            if not self.skip and "Apple-interchange-newline" not in (a.get("class") or ""):
                self.out.flush()
            return
        if tag in self.VOID:
            return
        _, st, para, pre = self.stack[-1]
        st, para, css = dict(st), dict(para), _css(a.get("style"))
        if tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6", "th"):
            st["b"] = 1
        if tag in ("i", "em"):
            st["i"] = 1
        if tag == "u":
            st["u"] = 1
        if tag in ("s", "strike", "del"):
            st["s"] = 1
        if tag == "mark":
            st["h"] = "#ffff00"
        if tag == "font" and a.get("color"):
            st["c"] = a["color"]
        if "font-weight" in css:                  # Google Docs оборачивает всё в <b style="font-weight:normal">
            w = css["font-weight"]
            st["b"] = w in ("bold", "bolder") or (w.isdigit() and int(w) >= 600)
        if "font-style" in css:
            st["i"] = css["font-style"] == "italic"
        deco = css.get("text-decoration", "") + " " + css.get("text-decoration-line", "")
        if "underline" in deco and tag != "a":
            st["u"] = 1
        if "line-through" in deco:
            st["s"] = 1
        if "color" in css:
            st["c"] = css["color"]
        bg = css.get("background-color") or css.get("background")
        if bg and tag not in ("body", "table", "div"):
            st["h"] = color(bg.split()[0] if not bg.startswith("rgb") else bg)
        if css.get("mso-highlight"):
            st["h"] = HIGHLIGHT.get(css["mso-highlight"], css["mso-highlight"])
        if "white-space" in css:
            pre = css["white-space"].startswith("pre")
        pre = pre or tag == "pre"

        if tag in self.BLOCK:
            if self.out.runs and not (self.cell and tag == "p"):
                self.out.flush()
            align = css.get("text-align") or a.get("align")
            if align:
                para["align"] = ALIGN.get(align)
            left = css.get("margin-left")
            if left is None and len(css.get("margin", "").split()) == 4:
                left = css["margin"].split()[3]
            if left is not None:
                para["ind"] = _em(left)
            if "text-indent" in css:
                para["first"] = _em(css["text-indent"])
        if tag in ("ul", "ol"):
            start = a.get("start") or "1"
            kind = css.get("list-style-type") or {"a": "lower-alpha", "A": "upper-alpha", "i": "lower-roman",
                                                  "I": "upper-roman"}.get(a.get("type"), "")
            self.lists.append([int(start) if start.isdigit() else 1, kind or ("bullet" if tag == "ul" else "decimal")])
            para.pop("ind", None)
        if tag == "li":
            n, kind = self.lists[-1] if self.lists else (1, "bullet")
            kind = css.get("list-style-type") or kind
            if (a.get("value") or "").isdigit():
                n = int(a["value"])
            level = int(a["aria-level"]) if (a.get("aria-level") or "").isdigit() else max(1, len(self.lists))
            para["num"] = {"bullet": "•", "disc": "•", "circle": "◦", "square": "▪", "none": ""}.get(kind, number(n, kind) + ".")
            para["ind"] = max(para.get("ind", 0), 2 * level)
            para["first"] = -1.5
            if self.lists:
                self.lists[-1][0] = n + 1
        if tag == "tr":
            self.cell = False
        if tag in ("td", "th"):
            if self.cell and self.out.runs:
                self.out.add("\t", {})
            self.cell = True
        if tag in self.BLOCK:
            self.out.para = dict(para)
        self.stack.append((tag, st, para, pre))

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        i = next((k for k in range(len(self.stack) - 1, 0, -1) if self.stack[k][0] == tag), None)
        if i is None:
            return
        del self.stack[i:]
        if tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        if tag in self.BLOCK:
            if tag == "tr":
                self.cell = False
            if self.out.runs and not (self.cell and tag == "p"):
                self.out.flush()
            self.out.para = dict(self.stack[-1][2])

    def handle_data(self, data):
        if self.skip:
            return
        _, st, para, pre = self.stack[-1]
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        if not pre:
            data = re.sub(r"[ \t\n]+", " ", data)
            if not self.out.runs or self.out.runs[-1][0].endswith(" "):
                data = data.lstrip(" ")
        for n, part in enumerate(data.replace("\xa0", " ").split("\n")):
            if n:
                self.out.flush()
            if part:
                if not self.out.runs:
                    self.out.para = dict(para)
                self.out.add(part, st)


def read_html(html):
    if len(html) > 8_000_000:
        raise ValueError("фрагмент слишком большой: загрузите сценарий файлом")
    p = _Html()
    p.feed(html)
    p.close()
    if p.out.runs:
        p.out.flush()
    return p.out.result()


# ---------------------------------------------------------------- правки текста
def _line_ops(old, new):
    a, b = old.split("\n"), new.split("\n")
    return a, b, difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()


def remap(fmt, old, new):
    """Текст поправили: перенести оформление на неизменившиеся буквы и абзацы. Вставленное внутри одинаково
    оформленного куска получает то же оформление."""
    if old == new:
        return fmt
    a, b, ops = _line_ops(old, new)
    src, dst = _chars(fmt, len(old)), [{}] * len(new)
    paras = {}

    def offsets(lines):
        out, at = [], 0
        for x in lines:
            out.append(at)
            at += len(x) + 1
        out.append(at)
        return out
    ao, bo = offsets(a), offsets(b)
    for tag, i1, i2, j1, j2 in ops:
        for k in range(min(i2 - i1, j2 - j1)):
            if str(i1 + k) in fmt["paras"]:
                paras[str(j1 + k)] = fmt["paras"][str(i1 + k)]
        x1, x2, y1, y2 = ao[i1], min(ao[i2], len(old)), bo[j1], min(bo[j2], len(new))
        if tag == "equal":
            dst[y1:y2] = src[x1:x2]
        elif tag == "replace":
            if (x2 - x1) * (y2 - y1) > 25_000_000:
                continue
            for t, p1, p2, q1, q2 in difflib.SequenceMatcher(None, old[x1:x2], new[y1:y2], autojunk=False).get_opcodes():
                if t == "equal":
                    dst[y1 + q1:y1 + q2] = src[x1 + p1:x1 + p2]
                elif q2 > q1:
                    was = src[x1 + p1:x1 + p2]
                    if was and all(s == was[0] for s in was):
                        st = was[0]
                    else:
                        left = src[x1 + p1 - 1] if x1 + p1 > 0 else {}
                        right = src[x1 + p2] if x1 + p2 < len(old) else {}
                        st = left if left == right else {}
                    dst[y1 + q1:y1 + q2] = [st] * (q2 - q1)
    dst = [{} if new[i] == "\n" else s for i, s in enumerate(dst)]
    return {"spans": _spans(dst), "paras": paras}


def splice(text, fmt, start, end, piece, piece_fmt):
    """Вставить оформленный фрагмент вместо text[start:end]."""
    new = text[:start] + piece + text[end:]
    styles = _chars(fmt, len(text))
    styles[start:end] = _chars(piece_fmt, len(piece))
    first = text.count("\n", 0, start)
    last = text.count("\n", 0, end)
    added = piece.count("\n")
    at_start = start == 0 or text[start - 1] == "\n"
    paras = {}
    for k, v in fmt["paras"].items():
        n = int(k)
        if n < first or (n == first and not at_start):
            paras[str(n)] = v
        elif n > last:
            paras[str(n - (last - first) + added)] = v
    for k, v in piece_fmt["paras"].items():
        if int(k) or at_start:
            paras[str(first + int(k))] = v
    return new, {"spans": _spans(styles), "paras": paras}
