"""Сценарий: сплошной текст, метки кью в нём и позиция «мы здесь». Про веб и звук ничего не знает.

Метки бывают двух видов:
  инлайн    ставятся мышью в пульте, хранятся отдельно от текста: {id, cue, start, end, quote, before, after, lost}
  разметка  напечатаны прямо в тексте: [#12] (по номеру кью) или {трек: Финал} / {кью: Финал} (по названию).
            Не хранятся: разбираются из текста заново, поэтому переезжают вместе с ним.

Инлайн-метка помнит выделенный кусок (quote) и текст вокруг (before / after). После замены сценария relocate()
ищет это место заново. Лучше «потерять» метку и показать это, чем молча повесить кью не туда.

Все позиции считаются в символах Юникода (code points), переводы строк только \\n.
"""
import difflib
import re
import unicodedata

import formatting

CONTEXT = 60                      # сколько символов до и после метки запоминать
MAX_QUOTE = 300                   # длиннее выделение не нужно: метка держится за начало фразы
MAX_TEXT = 2_000_000
TAG = re.compile(r"\[\s*#\s*([^\]\n]{1,20}?)\s*\]|\{\s*(?:трек|кью)\s*:\s*([^}\n]{1,150}?)\s*\}", re.IGNORECASE)


def clean_text(text):
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("﻿", "")
    text = unicodedata.normalize("NFC", text)
    if len(text) > MAX_TEXT:
        raise ValueError("сценарий слишком большой")
    return text


# ---------------------------------------------------------------- чтение файла
def read_file(data, name=""):
    """Байты загруженного файла (.txt, .md, .docx) -> (текст, оформление). Оформление есть только у .docx."""
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    if ext == "docx":
        text, fmt = formatting.read_docx(data)
        return clean_text(text), fmt
    if ext in ("doc", "pdf", "rtf", "odt", "pages"):
        raise ValueError(f"формат .{ext} не читается: сохраните сценарий как .docx или .txt")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return clean_text(data.decode("utf-16")), formatting.empty()
    try:
        return clean_text(data.decode("utf-8-sig")), formatting.empty()
    except UnicodeDecodeError:
        return clean_text(data.decode("cp1251", errors="replace")), formatting.empty()     # старый «Блокнот»


def paste(current, fmt, base, start, end, html, plain):
    """Вставка в редактор из буфера с оформлением. fmt относится к тексту base, current: что в поле сейчас."""
    base, current = clean_text(base), clean_text(current)
    fmt = formatting.remap(formatting.clean(fmt, len(base)), base, current)
    start = max(0, min(int(start), len(current)))
    end = max(start, min(int(end), len(current)))
    piece, piece_fmt = formatting.read_html(str(html or ""))
    if not (piece_fmt["spans"] or piece_fmt["paras"]) or not piece:       # оформления нет: берём обычный текст
        piece, piece_fmt = clean_text(plain), formatting.empty()
    text, fmt = formatting.splice(current, fmt, start, end, piece, piece_fmt)
    return clean_text(text), fmt, start + len(piece)


# ---------------------------------------------------------------- разметка в тексте
def _key(s):
    return " ".join(str(s or "").split()).casefold().replace("ё", "е")


def parse_tags(text, cues):
    """cues: [(кью, верхний уровень?)]. Возвращает метки из разметки; cue = None, если такой кью нет."""
    ordered = sorted(cues, key=lambda x: not x[1])          # одинаковые номера и названия: сначала основной список
    out = []
    for n, m in enumerate(TAG.finditer(text)):
        number, name = m.group(1), m.group(2)
        if number is not None:
            hits = [c for c, _ in ordered if _key(c.get("number")) == _key(number)]
        else:
            hits = [c for c, _ in ordered if _key(c.get("name")) == _key(name)]
        out.append({"id": f"tag{n}", "tag": True, "start": m.start(), "end": m.end(), "quote": m.group(0),
                    "cue": hits[0]["id"] if hits else None, "lost": False})
    return out


# ---------------------------------------------------------------- якоря
def anchor(text, start, end):
    start, end = int(start), int(end)
    if not 0 <= start < end <= len(text):
        raise ValueError("выделите фрагмент сценария")
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start == end:
        raise ValueError("выделите фрагмент сценария")
    end = min(end, start + MAX_QUOTE)
    return {"start": start, "end": end, "quote": text[start:end],
            "before": text[max(0, start - CONTEXT):start], "after": text[end:end + CONTEXT], "lost": False}


def _similar(a, b):
    if not a and not b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _context(text, start, end, mark):
    """0..1: насколько окружение места похоже на запомненное. Лучшая сторона весит больше: абзац перед меткой
    могли переписать целиком, а после неё всё осталось."""
    b, a = mark.get("before", ""), mark.get("after", "")
    sides = []                                            # пустая сторона (метка у края текста) ни о чём не говорит
    if b:
        sides.append(_similar(b, text[max(0, start - len(b)):start]))
    if a:
        sides.append(_similar(a, text[end:end + len(a)]))
    if not sides:
        return 1.0
    return 0.7 * max(sides) + 0.3 * min(sides)


def _occurrences(text, needle, limit=200):
    i = text.find(needle) if needle else -1
    while i >= 0 and limit:
        yield i
        limit -= 1
        i = text.find(needle, i + 1)


def _find_exact(text, mark, hint):
    quote = mark["quote"]
    hits = [(_context(text, i, i + len(quote), mark), -abs(i - hint), i) for i in _occurrences(text, quote)]
    if not hits:
        return None
    hits.sort(reverse=True)
    score, _, i = hits[0]
    # длинная неповторяющаяся фраза узнаётся сама по себе; короткое слово только вместе с окружением
    if score >= 0.5 or (len(hits) == 1 and (len(quote) >= 20 or len(quote) >= 10 and score >= 0.3)):
        return i, i + len(quote)
    return None


def _find_fuzzy(text, mark, hint):
    """Саму фразу подправили. Кандидаты: места рядом с уцелевшими кусками фразы и окружения."""
    quote, before, after = mark["quote"], mark.get("before", ""), mark.get("after", "")
    n = len(quote)
    if n < 8:                                        # на коротком слове нечёткий поиск только врёт
        return None
    starts = set()
    piece = max(6, n // 3)
    for off in range(0, n - piece + 1, max(1, piece // 2)):
        starts.update(i - off for i in _occurrences(text, quote[off:off + piece], 20))
    if len(before) >= 10:
        starts.update(i + 15 if len(before) >= 15 else i + len(before)
                      for i in _occurrences(text, before[-15:], 20))
    best = None
    sm = difflib.SequenceMatcher(None, autojunk=False)
    sm.set_seq2(quote)
    for s in starts:
        lo = max(0, s - 8)
        window = text[lo:s + n + n // 3 + 8]
        sm.set_seq1(window)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 3]
        if not blocks:
            continue
        a, b = lo + blocks[0].a, lo + blocks[-1].a + blocks[-1].size
        while a > 0 and text[a - 1].isalnum() and text[a].isalnum():      # до границ слов
            a -= 1
        while b < len(text) and text[b - 1].isalnum() and text[b].isalnum():
            b += 1
        likeness = _similar(quote, text[a:b])
        ctx = _context(text, a, b, mark)
        if likeness >= 0.65 and ctx >= 0.5:
            cand = (likeness + ctx, -abs(a - hint), a, b)
            best = cand if best is None or cand > best else best
    return (best[2], best[3]) if best else None


def relocate(marks, old_text, new_text):
    """Перенести инлайн-метки на новый текст (меняет marks на месте). Возвращает (на месте, переехали, потеряны)."""
    kept = moved = lost = 0
    for m in marks:
        was_lost = m.get("lost")
        hint = int(m.get("start", 0) * len(new_text) / max(len(old_text), 1))
        hit = _find_exact(new_text, m, hint) or _find_fuzzy(new_text, m, hint)
        if not hit:
            m["lost"] = True          # якорь сохраняется: вернут кусок в следующей редакции, метка найдётся сама
            lost += 1
            continue
        same = not was_lost and hit[0] == m.get("start") and new_text[hit[0]:hit[1]] == m["quote"]
        m.update(anchor(new_text, *hit))
        kept += same
        moved += not same
    return kept, moved, lost


# ---------------------------------------------------------------- очередь и позиция
def cursor_for(pos, marks, order, cursor):
    """Оператор встал в позицию pos. Какая кью теперь следующая?
    marks: живые метки; order: id кью основного списка по порядку; cursor: что было следующим.
    Следующей становится кью первой метки от pos и ниже. Кью без меток, стоящие прямо перед ней
    (служебные «стоп», паузы), не проскакиваются, если курсор уже на одной из них."""
    index = {c: i for i, c in enumerate(order)}
    top = sorted((m["start"], index[m["cue"]]) for m in marks if m.get("cue") in index)
    if not top:
        return cursor
    marked = {i for _, i in top}
    target = next((i for start, i in top if start >= pos), None)
    if target is None:                                  # ниже меток нет: хвост списка после последней отмеченной
        target = top[-1][1] + 1
        return cursor if cursor >= target and not marked & set(range(target, cursor)) else target
    if cursor <= target and not marked & set(range(cursor, target)):
        return cursor
    return target
