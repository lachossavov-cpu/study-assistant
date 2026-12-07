#!/usr/bin/env python3
"""Everything in Brightspace that asks the student to do something, not only hand-in folders.

The app used to read submission folders and announcements, and nothing else. Measured on a
real account (Nov 2026), that missed:
  * the Spanish homework — CHECKLISTS ("Para lunes 30 de noviembre") in the content of a
    course, with no due date anywhere else in the API
  * a discussion due that same evening ("Questions OnLogic") and a content item with a
    date — both in Brightspace's own "Work To Do", which the app never asked for

This turns both into tasks, mechanically, with no model involved. (Requirements that are
only WRITTEN on content pages — "pay before 10 September" — need reading with
understanding; that is tools/briefs.py, `ensure_page_tasks`.)

Every task made here carries a `source_key`, so the next check updates it instead of
adding it again, and the person's own changes (status, notes) survive.
"""
import html
import re
from datetime import datetime, timedelta
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

MONTHS = {}
for i, names in enumerate([
        ("january", "jan", "enero", "januari"), ("february", "feb", "febrero", "februari"),
        ("march", "mar", "marzo", "maart"), ("april", "apr", "abril"),
        ("may", "mayo", "mei"), ("june", "jun", "junio", "juni"),
        ("july", "jul", "julio", "juli"), ("august", "aug", "agosto", "augustus"),
        ("september", "sep", "sept", "septiembre", "setiembre"),
        ("october", "oct", "octubre", "oktober", "okt"), ("november", "nov", "noviembre"),
        ("december", "dec", "diciembre")], start=1):
    for n in names:
        MONTHS[n] = i
_MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:de\s+|of\s+)?({_MONTH_RE})\b\.?", re.I)
_MONTH_DAY = re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)

OLD_AFTER_DAYS = 14        # homework this far past its date goes to "Older homework"

# Foreign-language classes. Every student takes ONE, but the course shows all of them:
# "Languages / Chinese / Character sheets" sits next to "Languages / Spanish / Deberes".
# The student says which in setup (profile.language), and anything that is plainly for
# another language is left out — the pages are not read, the homework is not listed.
# A homework title rarely names its language ("Deberes para el 27 de noviembre"), so the
# words such a title is written in count too. Dutch has names only: the school itself
# writes in Dutch, and its admin pages would all look like Dutch homework.
LANGUAGES = {
    "Spanish": (r"spanish|espa[ñn]ol|castellano",
                r"\bdeberes\b|\btareas?\b|\bpara (el |la )?(lunes|martes|mi[eé]rcoles|jueves|viernes)\b|\bsemana\b"),
    "French": (r"french|fran[çc]ais", r"\bdevoirs\b|\bsemaine\b|\bpour (le )?(lundi|mardi|mercredi|jeudi|vendredi)\b"),
    "German": (r"german|deutsch", r"\bhausaufgaben?\b|\bf[üu]r (montag|dienstag|mittwoch|donnerstag|freitag)\b|\bwoche\b"),
    "Dutch": (r"\bdutch\b|nederlandse les", r"\bhuiswerk\b"),
    "Chinese": (r"chinese|mandarin|\bhanzi\b|\bpinyin\b", r"[一-鿿]"),
    "Italian": (r"italian|italiano", r"\bcompiti\b"),
    "Arabic": (r"arabic", r"[؀-ۿ]"),
    "Japanese": (r"japanese|nihongo", r"[぀-ヿ]"),
}


def offered_languages(toc):
    """The language classes the school actually runs, read from the course content:
    every "Languages / <name> / ..." module. On Avans: Chinese, French, German, Spanish.
    "Languages taster sessions" is a sampler for everyone, not a class of its own."""
    found = set()
    for rows in (toc or {}).values():
        for r in rows or []:
            parts = [p.strip() for p in str(r.get("where") or "").split(" / ")]
            for i, seg in enumerate(parts[:-1]):
                if re.fullmatch(r"(foreign )?languages?", seg, re.I) and parts[i + 1]:
                    found.add(parts[i + 1][:40])
    return sorted(found)


_OFFERED = {"mtime": None, "names": []}
# Before the first check there is nothing read yet: offer what Avans runs, not every
# language the filter happens to know (Dutch, Italian, … are not classes there).
FIRST_OFFER = ("Chinese", "French", "German", "Spanish")


def school_languages():
    """What setup offers: the classes found in Brightspace at the last check, or — before
    the first check — the built-in list."""
    import paths                                         # noqa: PLC0415
    f = paths.HOME / "data" / "tasks.json"
    try:
        m = f.stat().st_mtime
        if m != _OFFERED["mtime"]:
            import json                                  # noqa: PLC0415
            _OFFERED.update(mtime=m, names=json.loads(f.read_text(encoding="utf-8")).get("languages") or [])
    except (OSError, ValueError):
        pass
    return list(_OFFERED["names"]) or list(FIRST_OFFER)


def _patterns():
    """The built-in words for each language, plus a plain name match for any class the
    school runs that the list does not know."""
    pats = dict(LANGUAGES)
    for name in _OFFERED["names"]:
        if name not in pats:
            pats[name] = (re.escape(name), r"(?!x)x")
    return pats


def my_language():
    """What the student picked in setup, or "" — then nothing is filtered."""
    import paths                                         # noqa: PLC0415
    lang = ((paths.read_config() or {}).get("profile") or {}).get("language") or ""
    return lang if lang in LANGUAGES or lang in school_languages() else ""


def languages_in(title, path=""):
    """The foreign languages a title (by its words or a name) or a path (by name) is about."""
    found = set()
    for lang, (names, words) in _patterns().items():
        if re.search(names, f"{title} {path}", re.I) or re.search(words, title or "", re.I):
            found.add(lang)
    return found


def for_me(t, mine=None):
    """Is this task the student's own — i.e. not another language group's? A folder knows
    the module it is linked from (`where`); every task has its title."""
    return not for_other_language(t.get("title") or "", t.get("where") or "", mine)


def month_window(now=None):
    """(previous month's first day, this month's first day, last day of next month).

    The beta shows one month ahead, the way people plan: in December, December and
    January. Everything later, undated or old is one click away, not on the list.
    "Recently missed" reaches back to the start of last month."""
    from datetime import date, datetime, timedelta       # noqa: PLC0415
    today = (now or datetime.now()).date()
    first = today.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)              # next month
    after = (nxt + timedelta(days=32)).replace(day=1)               # the month after that
    prev = (first - timedelta(days=1)).replace(day=1)
    return prev, first, after - timedelta(days=1)


def horizon(t, now=None, starts=None):
    """Where a task belongs in the month view:
      now          due from today to the end of next month
      overdue      missed, due since the start of last month
      overdue_old  missed before that
      later        due after next month
      undated      no deadline
      covered      a resit of something handed in, or old (see covered())"""
    from datetime import date, datetime                  # noqa: PLC0415
    if covered(t, starts, now):
        return "covered"
    due = str(t.get("due") or "")[:10]
    try:
        d = date.fromisoformat(due)
    except ValueError:
        return "undated"
    prev, _first, end = month_window(now)
    today = (now or datetime.now()).date()
    if d < today:
        return "overdue" if d >= prev else "overdue_old"
    return "now" if d <= end else "later"


def covered(t, starts=None, now=None):
    """Collapsed away on the dashboard: a resit of something already handed in, or
    homework long past. Real, but not "overdue" in the sense of something to do now."""
    return bool(t.get("resit_covered") or t.get("old_homework") or older(t, starts, now))


# "1920. IR 1 hand in", "21/22 Q4-Q1 Thesis Opp1", "Oral Defenses June 2021"
_ACADEMIC = re.compile(r"(?<!\d)(\d{2})\s?[/-]?\s?(\d{2})(?!\d)")
_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
QUARTER_WEEKS = 11          # an Avans quarter is 10 weeks; one more for its exams


def older(t, starts=None, now=None):
    """Plainly from an earlier time, with nothing to say it still matters:
      * a title naming a school year two or more years back (a 2019/20 hand-in folder);
      * undated "Week N" / "Day N" preparation from a course that started more than a
        quarter ago — that week has been and gone.
    Never anything with a date of its own: a dated task is judged by its date."""
    from datetime import datetime                        # noqa: PLC0415
    now = now or datetime.now()
    this_year = now.year if now.month >= 8 else now.year - 1        # school year starts in August
    title = t.get("title") or ""
    for a, b in _ACADEMIC.findall(title):
        a, b = int(a), int(b)
        if b == (a + 1) % 100 and 2000 + a <= this_year - 2:
            return True
    if not _ACADEMIC.search(title) and any(int(y) <= this_year - 2 for y in _YEAR.findall(title)):
        return True
    if t.get("due"):
        return False
    where = t.get("where") or ""
    if not re.search(r"\b(week|day|dag|semana)\s*\d+\b", where, re.I):
        return False
    start = (starts or {}).get(str(t.get("source_unit") or ""))
    try:
        began = datetime.fromisoformat(str(start).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return False
    return (now - began).days > QUARTER_WEEKS * 7


def for_other_language(title, path="", mine=None):
    """True when this is plainly another language class's material. Unsure → False."""
    mine = my_language() if mine is None else mine
    if not mine:
        return False
    found = languages_in(title, path)
    return bool(found) and mine not in found


def date_in_title(text, now=None):
    """'Para lunes 30 de noviembre' -> 2026-11-30T23:59. The year is the one that puts the
    date nearest to today, since a weekly homework title never states it. None if absent."""
    now = now or datetime.now()
    m = _DAY_MONTH.search(text or "")
    if m:
        day, month = int(m.group(1)), MONTHS[m.group(2).lower()]
    else:
        m = _MONTH_DAY.search(text or "")
        if not m:
            return None
        month, day = MONTHS[m.group(1).lower()], int(m.group(2))
    best = None
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            d = datetime(year, month, day, 23, 59)
        except ValueError:
            continue
        if best is None or abs(d - now) < abs(best - now):
            best = d
    return best.isoformat(timespec="minutes") if best else None


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "item"


def _clean(text):
    """Brightspace hands out text with HTML entities still in it ("&#233;l car&#225;cter")."""
    return re.sub(r"[ 	]+", " ", html.unescape(html.unescape(text or ""))).strip()


def _lines(text):
    """One line per point — the card is a narrow pre-wrap column (see CLAUDE.md)."""
    text = _clean(text)
    parts = re.split(r"\s*(?:\n+|(?<=\S)\s+-(?=\s*[A-ZÁÉÍÓÚ¿¡a-z])|•)\s*", text or "")
    return "\n".join(p.strip(" -") for p in parts if p.strip(" -"))


def _abs(base, url):
    url = url or ""
    return url if url.startswith("http") else (f"{base}{url}" if url.startswith("/") else "")


def checklist_task(c, base, course_names, now=None):
    now = now or datetime.now()
    due = next((it["due"] for it in c.get("items") or [] if it.get("due")), None)
    due = _local(due) if due else date_in_title(c["name"], now)
    steps = c.get("text") or ""
    items = [_clean(i["name"]) + (f": {_clean(i['text'])}" if i.get("text") else "")
             for i in c.get("items") or []]
    instructions = "\n".join(x for x in [_lines(steps)] + items if x)
    old = bool(due) and datetime.fromisoformat(due) < now - timedelta(days=OLD_AFTER_DAYS)
    return {
        "source_key": f"checklist:{c['ou']}:{c['id']}",
        "id": f"{_slug(c['name'])}-cl{c['id']}",
        "title": _clean(c["name"]),
        "type": "homework",
        "due": due,
        "auto": True,
        "source_unit": str(c["ou"]),
        "course": course_names.get(str(c["ou"]), ""),
        "source_url": f"{base}/d2l/lms/checklist/viewchecklist.d2l?ou={c['ou']}&checklistId={c['id']}",
        "description": "",
        "instructions": instructions,
        "instructions_source": "Brightspace checklist (as the lecturer wrote it)",
        "deliverables": [], "requirements": [], "resources": [],
        "old_homework": old,
    }


def _kind(item):
    u = (item.get("url") or "").lower()
    if "/dropbox/" in u or item.get("type") == 3:
        return None                                   # folders have their own, richer path
    if item.get("type") == 6:
        return "discussion"                           # its link goes through content
    if "checklist" in u:
        return None                                   # checklists come from their own API
    for needle, kind in (("discussion", "discussion"), ("quiz", "quiz"), ("survey", "survey"),
                         ("content", "content")):
        if needle in u:
            return kind
    return {6: "discussion", 1: "content"}.get(item.get("type"), "activity")


def worktodo_task(item, base, course_names):
    kind = _kind(item)
    if not kind:
        return None
    return {
        "source_key": f"wtd:{item['ou']}:{item.get('id') or _slug(item['title'])}",
        "id": f"{_slug(item['title'])}-{kind[:4]}{item.get('id') or ''}",
        "title": _clean(item["title"]),
        "type": kind,
        "due": _local(item.get("due")),
        "auto": True,
        "source_unit": str(item["ou"]),
        "course": course_names.get(str(item["ou"]), ""),
        "source_url": _abs(base, item.get("url")),
        "description": "", "deliverables": [], "requirements": [], "resources": [],
        "done_in_brightspace": bool(item.get("done")),
    }


def _local(dt_utc):
    if not dt_utc:
        return None
    try:
        d = datetime.fromisoformat(str(dt_utc).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo:
        d = d.astimezone().replace(tzinfo=None)
    return d.isoformat(timespec="minutes")


# fields a check may refresh; status, notes, priority and the rest are the person's
REFRESHED = ("title", "type", "due", "source_url", "course", "source_unit", "instructions",
             "instructions_source", "old_homework")


def merge(db, fresh, now_iso):
    """Add new ones, refresh known ones by `source_key`. Returns (added, updated) titles."""
    by_key = {t.get("source_key"): t for t in db["tasks"] if t.get("source_key")}
    ids = {t["id"] for t in db["tasks"]}
    added, updated = [], []
    for f in fresh:
        old = by_key.get(f["source_key"])
        done_there = f.pop("done_in_brightspace", False)
        if old is None:
            if f["id"] in ids:
                f["id"] = f"{f['id']}-{len(ids)}"
            f.update(status="done" if done_there else "todo", priority=3, notes="",
                     first_seen=now_iso, last_seen=now_iso)
            if done_there:
                f["completed"] = now_iso
            db["tasks"].append(f)
            ids.add(f["id"])
            added.append(f["title"])
            continue
        changed = False
        for k in REFRESHED:
            if k in f and old.get(k) != f[k]:
                # a brief written by the summary service outranks the plain checklist text
                if k in ("instructions", "instructions_source") and old.get("brief_key"):
                    continue
                old[k] = f[k]
                changed = True
        old["last_seen"] = now_iso
        if changed:
            updated.append(old["title"])
    return added, updated


def collect(data, base, course_names, now=None, mine=None):
    """All checklist and Work To Do tasks found in one fetch, minus other language classes'."""
    out = [checklist_task(c, base, course_names, now) for c in data.get("checklists") or []]
    for item in data.get("worktodo") or []:
        t = worktodo_task(item, base, course_names)
        if t:
            out.append(t)
    return [t for t in out if not for_other_language(t["title"], "", mine)]
