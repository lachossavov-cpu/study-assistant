#!/usr/bin/env python3
"""Get a summary and a step-by-step plan for each assignment, from the briefs service.

The beta has no Claude session of its own, so the reading is done by a small service
(briefs-server/) that holds the API key and asks Claude Opus 5.5. Each assignment is
written up ONCE: the first student in a course pays for it, every classmate after that
gets the stored copy straight away.

  1. a key is made from what identifies the brief without downloading anything: the
     school, the course, the documents' ids and change dates, and the assignment's name
     without the sit/resit words (a resit shares the brief of its first attempt)
  2. the service is asked for that key; if it has it, done
  3. if not, the documents are downloaded through THIS student's signed-in Brightspace,
     sent to the service, and the brief comes back

What leaves the computer: the assignment's documents (to the service and to Anthropic,
which writes the summary) — never the student's name, grades or anything else. The
setup screen and the download page say so; `features.briefs: false` turns it off.
"""
import base64
import hashlib
import http.client
import io
import json
import re
import socket
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cdp                      # noqa: E402

MAX_NEW_PER_RUN = 4             # a sync must not turn into minutes of uploading
MAX_DOC_BYTES = 14 * 1024 * 1024
TIMEOUT = 120                   # writing a brief takes Opus a little while


def service_url() -> str:
    if not cdp.cfg("features", "briefs", default=False):
        return ""
    return str(cdp.cfg("briefs", "url", default="") or "").rstrip("/")


def brief_key(task) -> str | None:
    """Same documents + same assignment = same key, for every student in the course."""
    import autosync                                       # noqa: PLC0415 - avoid a cycle
    docs = task.get("brief_docs") or []
    if not docs:
        return None
    parts = [cdp.bs_host(), str(task.get("source_unit") or ""),
             autosync._assignment_key(task.get("title"))]
    parts += sorted(f"{d.get('id')}:{d.get('mod') or ''}" for d in docs)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def format_brief(b: dict) -> str:
    """The card's "What you have to do" text. One item per line, never wrapped by hand:
    the card is a narrow column with pre-wrap, and hard breaks read like clippings."""
    out = [b.get("summary", "").strip(), ""]
    steps = [s for s in b.get("steps") or [] if s.strip()]
    if steps:
        out += ["Steps:"] + [f"{i}. {s.strip()}" for i, s in enumerate(steps, 1)] + [""]
    watch = [s for s in b.get("watch_out") or [] if s.strip()]
    if watch:
        out += ["What costs points:"] + [f"- {s.strip()}" for s in watch] + [""]
    if b.get("hand_in"):
        out += [f"Hand in: {b['hand_in'].strip()}"]
    return "\n".join(out).strip()


# ---------------------------------------------------------------- documents

def office_text(data: bytes) -> str:
    """Plain text out of a .docx or .pptx — Claude reads PDF and text, not Office files,
    and there is no library for it in the app (a new one would need a new download)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return ""
    names = sorted(n for n in z.namelist()
                   if n == "word/document.xml" or re.match(r"ppt/slides/slide\d+\.xml$", n))
    names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)) if "slide" in n else 0)
    chunks = []
    for n in names:
        xml = z.read(n).decode("utf-8", "replace")
        xml = re.sub(r"</w:p>|</a:p>", "\n", xml)
        xml = re.sub(r"<w:tab/>", "\t", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        text = (text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&apos;", "'"))
        chunks.append(re.sub(r"\n\s*\n+", "\n", text).strip())
    return "\n\n".join(c for c in chunks if c)


def prepare(name: str, data: bytes, mime: str):
    """(filename, bytes, mime) ready for the service, or None if it cannot be read."""
    low = name.lower()
    if data[:4] == b"%PDF" or "pdf" in mime:
        return (name if low.endswith(".pdf") else name + ".pdf", data, "application/pdf")
    if low.endswith((".docx", ".pptx")) or "officedocument" in mime:
        text = office_text(data)
        return (re.sub(r"\.\w+$", "", name) + ".txt", text.encode("utf-8"), "text/plain") if text else None
    if mime.startswith("text/") or low.endswith((".txt", ".md")):
        return (name, data, "text/plain")
    return None


DOWNLOAD_JS = r"""
(async () => {
  const MAX = %(MAX)d, out = [];
  for (const p of %(PATHS)s) {
    try {
      const r = await fetch(encodeURI(p), {credentials: 'include'});
      if (!r.ok) { out.push({err: r.status}); continue; }
      // refuse by the announced size before reading the body: an image-heavy deck of
      // 60 MB took minutes to pull through only to be thrown away
      if (Number(r.headers.get('content-length') || 0) > MAX) {
        try { r.body && r.body.cancel(); } catch (e) {}
        out.push({err: 'too large'}); continue;
      }
      const b = new Uint8Array(await r.arrayBuffer());
      if (b.length > MAX) { out.push({err: 'too large'}); continue; }
      let s = '';
      for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
      out.push({mime: r.headers.get('content-type') || '', b64: btoa(s)});
    } catch (e) { out.push({err: String(e).slice(0, 100)}); }
  }
  return JSON.stringify(out);
})()
"""


def download_docs(docs, max_bytes=MAX_DOC_BYTES):
    """Fetch the documents in the signed-in Brightspace tab. [(name, bytes, mime) | None]"""
    tab = cdp.find(cdp.bs_host())
    if not tab:
        return [None] * len(docs)
    js = DOWNLOAD_JS % {"MAX": max_bytes, "PATHS": json.dumps([d["path"] for d in docs])}
    rows = json.loads(cdp.evaluate(tab, js, timeout=120) or "[]")
    out = []
    for d, r in zip(docs, rows):
        if r and r.get("err") == "too large":
            # downloaded fine, just not worth reading: different from a failed download,
            # which must be tried again (an expired session fails every download)
            out.append((Path(str(d.get("path") or "")).name, b"", "too-large"))
            continue
        if not r or r.get("err"):
            out.append(None)
            continue
        name = Path(str(d.get("path") or d.get("title") or "document")).name
        out.append((name, base64.b64decode(r["b64"]), r.get("mime") or ""))
    return out


# ---------------------------------------------------------------- the service

# Cloudflare answers Python's default agent ("Python-urllib/3.x") with 403 / error 1010
# before the request ever reaches the service. Seen on the first live call.
USER_AGENT = "StudyAssistant/1 (+https://github.com/lachossavov-cpu/study-assistant)"


_RESOLVED = {}


class _IPv4FirstConnection(http.client.HTTPSConnection):
    """Try IPv4 addresses before IPv6, and give each address at most 10 s to connect.

    Cloudflare publishes IPv6 addresses first, and on a network without working IPv6
    Python waits about 21 s on each of them before trying IPv4: measured 42 s for a
    request that takes 0.2 s over IPv4. Many home networks are like that.
    """

    def connect(self):
        # The last good answer is kept: seen 30 Nov 2026, name lookups failing on and off
        # for minutes ("getaddrinfo failed") while the service itself was fine — and the
        # whole first reading of a course failed with it.
        try:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            _RESOLVED[(self.host, self.port)] = infos
        except OSError:
            infos = _RESOLVED.get((self.host, self.port))
            if not infos:
                raise
        infos = sorted(infos, key=lambda i: i[0] != socket.AF_INET)
        err = OSError(f"no address for {self.host}")
        for family, kind, proto, _, addr in infos:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(10)
                sock.connect(addr)
                sock.settimeout(self.timeout)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as e:
                err = e
                sock.close()
        raise err


class _IPv4FirstHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4FirstConnection, req, context=self._context)


_OPENER = urllib.request.build_opener(_IPv4FirstHandler)


def _req(url, data=None, headers=None, method=None):
    headers = {"user-agent": USER_AGENT, **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {}


def _req_retry(url, data=None, headers=None, method=None, tries=3):
    """_req, again after 2 s and 6 s when the network itself fails (a name that will not
    resolve, a dropped connection). An answer from the service — even an error — is
    returned as it is."""
    import time                                          # noqa: PLC0415
    for i in range(tries):
        try:
            return _req(url, data, headers, method)
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(2 + 4 * i)


def upload(base, name, data, mime):
    boundary = "----assistant" + hashlib.sha1(data[:4096] + name.encode()).hexdigest()[:16]
    safe = re.sub(r'["\r\n\\]', "_", name)[:120]
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    s, j = _req(f"{base}/upload", body, {"content-type": f"multipart/form-data; boundary={boundary}"}, "POST")
    if s != 200 or "ticket" not in j:
        raise RuntimeError(f"upload refused ({s}: {j.get('error')})")
    return j["ticket"]


def ensure_briefs(db, fetch_docs=download_docs, base=None) -> dict:
    """Give every automatically found task with documents a brief. Returns counts.

    `fetch_docs` is injectable so the tests can run without a browser.
    """
    base = base if base is not None else service_url()
    out = {"written": [], "stored": [], "failed": []}
    if not base:
        return out
    new = 0
    for t in db.get("tasks", []):
        if t.get("status") in ("done", "dropped") or not t.get("auto"):
            continue
        key = brief_key(t)
        if not key or (t.get("brief_key") == key and t.get("instructions")):
            continue
        try:
            s, j = _req(f"{base}/brief?key={key}")
            if s == 200 and j.get("summary"):
                apply(t, key, j)
                out["stored"].append(t["title"])
                continue
            if new >= MAX_NEW_PER_RUN:
                continue                                  # next sync picks it up
            files = [f for f in (prepare(*d) if d else None for d in fetch_docs(t["brief_docs"])) if f]
            if not files:
                out["failed"].append({"title": t["title"], "why": "documents could not be read"})
                continue
            tickets = [{"ticket": upload(base, *f), "name": f[0]} for f in files]
            s, j = _req(f"{base}/brief", json.dumps({"key": key, "title": t["title"], "tickets": tickets}).encode(),
                        {"content-type": "application/json"}, "POST")
            new += 1
            if s == 200 and j.get("summary"):
                apply(t, key, j)
                out["written"].append(t["title"])
            else:
                out["failed"].append({"title": t["title"], "why": j.get("error") or f"HTTP {s}"})
                if s == 429:
                    break                                 # the cap is reached; stop asking today
        except (OSError, RuntimeError, ValueError) as e:
            out["failed"].append({"title": t.get("title"), "why": str(e)[:160]})
    return out


BRIEF_FIELDS = ("brief_key", "brief", "instructions", "instructions_source")


def run(teams_now: bool = False, lock=None) -> dict:
    """One pass: briefs for whatever is missing, saved without clobbering anything.

    Writing can take minutes, and the dashboard may change a task meanwhile (Done,
    Start). So the work is done on a copy, and only the brief fields are then copied
    onto a fresh read of the list.

    lock: held only while the signed-in browser is used (downloads, Teams), never while
    waiting for Opus — the first full reading of a course takes minutes, and holding
    the browser all that time would leave a Report press waiting behind it.
    """
    import contextlib                                    # noqa: PLC0415
    held = lock or contextlib.nullcontext()

    def with_browser(docs):
        with held:
            return download_docs(docs)
    import coursework                                    # noqa: PLC0415
    import tasks as tasks_mod                            # noqa: PLC0415
    work = tasks_mod.load()
    res = ensure_briefs(work, fetch_docs=with_browser)
    # Read the course (network, possibly minutes) BEFORE touching the saved list.
    page_tasks, page_res = page_tasks_for(work, lock=lock)
    res["pages"] = page_res
    chat_tasks, res["teams"] = teams_tasks_for(work, force=teams_now, lock=lock)
    page_tasks += chat_tasks
    if res["written"] or res["stored"] or page_tasks:
        made = {t["id"]: t for t in work.get("tasks", []) if t.get("brief_key")}
        db = tasks_mod.load()
        for t in db.get("tasks", []):
            src = made.get(t["id"])
            if src and src.get("brief_key") != t.get("brief_key"):
                for k in BRIEF_FIELDS:
                    t[k] = src.get(k)
        added, _ = coursework.merge(db, page_tasks, tasks_mod.now())
        res["pages"]["removed"] = prune_course_tasks(db, page_tasks, page_res)
        from_chats = {t["title"] for t in chat_tasks}
        res["pages"]["added"] = [a for a in added if a not in from_chats]
        res["teams"]["added"] = [a for a in added if a in from_chats]
        tasks_mod.save(db)
    if res["teams"].get("seen"):
        _save_seen(res["teams"].pop("seen"))             # only once the tasks are saved
    return res


def prune_course_tasks(db, fresh, report) -> list:
    """Drop course-reading tasks the latest COMPLETE reading no longer finds.

    The reading is redone when content changes, and the same thing can come back under
    a new title ("Spanish Sit Oral Assessment" → "… (chapters 2-5)"): without this, both
    stay on the list. Only after a reading with nothing failed and nothing left over, and
    only tasks nobody has touched — still to do, no notes, never started."""
    if report.get("failed") or report.get("left") or not report.get("parts"):
        return []
    keep = {t["source_key"] for t in fresh if t.get("source_key")}
    gone = [t for t in db.get("tasks", [])
            if str(t.get("source_key", "")).startswith("page:") and t["source_key"] not in keep
            and t.get("status", "todo") == "todo" and not t.get("notes")]
    ids = {id(t) for t in gone}
    db["tasks"] = [t for t in db["tasks"] if id(t) not in ids]
    return [t["title"] for t in gone]


# ---------------------------------------------------------------- reading course pages

def _tokens(s):
    return {w for w in re.findall(r"[a-z0-9]{3,}", (s or "").lower())
            if w not in {"the", "and", "for", "with", "your", "you", "sit", "resit", "week"}}


_CONTRASTS = (("oral", "written"), ("individual", "group"), ("presentation", "report"),
              ("exam", "assignment"))


def _same(a, b) -> bool:
    """Is page-task title `a` something already tracked as `b`? Word overlap, both ways."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    # Words that make two otherwise alike titles two different things: the oral and the
    # written exam share "Spanish Sit … Assessment (chapters 2-5)" and are still two.
    la, lb = (a or "").lower(), (b or "").lower()
    if set(re.findall(r"\d+", la)) != set(re.findall(r"\d+", lb)):
        return False                                     # Report 1 / Report 2, week 3 / week 4
    for x, y in _CONTRASTS:
        if (x in ta and y in tb) or (y in ta and x in tb):
            return False
    # against the LONGER title: measured against the shorter one, "Spanish Sit Written
    # Assessment" counted as the oral one (2 of its 3 words) and the written exam vanished
    return len(ta & tb) / max(len(ta), len(tb)) >= 0.6


# A course is read in parts: each module group (the first two levels of the content
# tree — "Languages / Spanish", "Block I / Assessment") with its pages AND its documents,
# and each course's recent announcements. Reading the whole course as one piece meant
# that one new slide re-read (and re-paid) everything; a part changes alone.
#
# A part's key depends only on the course content, never on who asks — so everyone in
# the course shares one reading and only the first pays. The language filter runs here,
# on the computer, before and after.
UNIT_VERSION = "u1"
UNIT_ITEMS = 8                  # pages + documents in one part
UNIT_PDFS = 4                   # the service takes at most 6 documents per reading
DOC_TEXT_MAX = 10000            # characters of one Word/PowerPoint/Excel file
PDF_MAX_BYTES = 8 * 1024 * 1024
PDF_MAX_PAGES = 40              # a 200-slide deck read as images costs more than it gives
UNITS_PER_RUN = 80              # the first full reading spreads over a few checks
PARALLEL_READS = 4
READ_EXT = ("pdf", "docx", "pptx", "xlsx", "txt")
NEWS_DAYS = 60


def load_course() -> dict:
    """What the last check saved for reading: pages, the content tree, announcements."""
    import paths                                         # noqa: PLC0415
    try:
        d = json.loads((paths.HOME / "data" / "pages.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"pages": d.get("pages") or [], "toc": d.get("toc") or {}, "news": d.get("news") or []}


def load_pages():
    return load_course()["pages"]


def _group(trail) -> str:
    parts = [x.strip() for x in str(trail or "").split(" / ") if x.strip()]
    return " / ".join(parts[:2]) or "Course"


def unit_key(u) -> str:
    sig = []
    for it in u["items"]:
        if it.get("ext"):
            sig.append(f"d{it['id']}:{it.get('mod') or ''}")
        else:
            sig.append(f"p{it['id']}:{it.get('mod') or ''}:"
                       f"{hashlib.sha1((it.get('text') or '').encode('utf-8')).hexdigest()[:12]}")
    raw = "\n".join([cdp.bs_host(), UNIT_VERSION, str(u["ou"]), u["name"]] + sorted(sig))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def content_units(course, mine=None, now=None) -> list:
    """The parts to read, each {ou, name, module, items, key}. Another language group's
    modules, documents and announcements are left out before anything is downloaded."""
    from datetime import datetime, timedelta             # noqa: PLC0415
    import coursework                                    # noqa: PLC0415
    now = now or datetime.now()
    groups = {}

    def unit(ou, name):
        return groups.setdefault((str(ou), name), {"pages": [], "docs": [], "module": None})

    for ou, rows in (course.get("toc") or {}).items():
        for r in rows or []:
            if r.get("hidden") or r.get("type") != "File":
                continue
            ext = str(r.get("url") or "").split("?")[0].rsplit(".", 1)[-1].lower()
            where = r.get("where") or ""
            if ext not in READ_EXT or coursework.for_other_language(r.get("title") or "", where, mine):
                continue
            u = unit(ou, _group(where))
            u["docs"].append({"id": r["id"], "title": r.get("title") or "", "path": r.get("url"),
                              "mod": r.get("mod") or "", "ext": ext, "where": where})
            mods = r.get("path") or []
            u["module"] = u["module"] or (mods[:2][-1] if mods else None)
    for pg in course.get("pages") or []:
        if not (pg.get("text") or "").strip():
            continue
        if coursework.for_other_language(pg.get("title") or "", pg.get("path") or "", mine):
            continue
        unit(pg["ou"], _group(pg.get("path") or pg.get("title")))["pages"].append(
            {"id": pg["id"], "title": pg.get("title") or "", "path": pg.get("path") or "",
             "text": pg["text"], "mod": pg.get("mod") or ""})
    # Announcements carry what is nowhere else: a cancelled class, a moved deadline, a
    # session to prepare for. Recent ones only — last term's do not need doing.
    cutoff = now - timedelta(days=NEWS_DAYS)
    for n in course.get("news") or []:
        when = str(n.get("start") or n.get("created") or "")
        try:
            at = datetime.fromisoformat(when.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            continue
        if at < cutoff or coursework.for_other_language(n.get("title") or "", "", mine):
            continue
        unit(n["ou"], "Announcements")["pages"].append(
            {"id": f"n{n['id']}", "title": n.get("title") or "",
             "path": f"Announcement of {when[:10]}: {n.get('title') or ''}",
             "text": n.get("body") or n.get("title") or "", "mod": when})
    out = []
    for (ou, name), g in sorted(groups.items()):
        if coursework.for_other_language("", name, mine):
            continue
        items = (sorted(g["pages"], key=lambda x: str(x["id"]))
                 + sorted(g["docs"], key=lambda x: str(x["id"])))
        part, pdfs = [], 0
        for it in items:
            pdf = it.get("ext") == "pdf"
            if part and (len(part) >= UNIT_ITEMS or (pdf and pdfs >= UNIT_PDFS)):
                out.append({"ou": ou, "name": name, "module": g["module"], "items": part})
                part, pdfs = [], 0
            part.append(it)
            pdfs += pdf
        if part:
            out.append({"ou": ou, "name": name, "module": g["module"], "items": part})
    for u in out:
        u["key"] = unit_key(u)
    return out


def xlsx_text(data: bytes) -> str:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        xml = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
    except (zipfile.BadZipFile, KeyError):
        return ""
    return "\n".join(re.sub(r"<[^>]+>", "", m) for m in re.findall(r"<si>(.*?)</si>", xml, re.S)).strip()


def pdf_pages(data: bytes) -> int:
    """Page count from the page objects; 0 when they are compressed (then the size cap
    is the only guard)."""
    return len(re.findall(rb"/Type\s*/Page(?![s\w])", data))


def doc_payload(it, blob):
    """('text', str) or ('pdf', (filename, bytes)) for one downloaded document, or None."""
    if not blob:
        return None
    name, data, _mime = blob
    if it.get("ext") == "pdf" or data[:4] == b"%PDF":
        if len(data) > PDF_MAX_BYTES or pdf_pages(data) > PDF_MAX_PAGES:
            return None
        return ("pdf", (name if name.lower().endswith(".pdf") else name + ".pdf", data))
    if it.get("ext") == "xlsx":
        text = xlsx_text(data)
    elif it.get("ext") in ("docx", "pptx"):
        text = office_text(data)
    else:
        text = data.decode("utf-8", "replace")
    text = text.strip()
    return ("text", text[:DOC_TEXT_MAX]) if text else None


def _empty_path():
    import paths                                         # noqa: PLC0415
    return paths.HOME / "data" / "parts_empty.json"


def page_tasks_for(db, pages=None, base=None, today=None, course=None,
                   fetch_docs=None, lock=None, budget=UNITS_PER_RUN):
    """Tasks the summary service finds in the courses' pages, documents and
    announcements. Returns (tasks ready for coursework.merge, a short report).

    Every part's reading is fetched every time (from the service's store when nothing
    changed — free and fast), so the full set comes back and coursework.merge keeps it
    current. Only parts the service has never seen are downloaded and read."""
    import contextlib                                    # noqa: PLC0415
    from concurrent.futures import ThreadPoolExecutor    # noqa: PLC0415
    from datetime import date                            # noqa: PLC0415
    import coursework                                    # noqa: PLC0415
    base = base if base is not None else service_url()
    report = {"courses": 0, "parts": 0, "cached": 0, "new": 0, "left": 0,
              "read": [], "stored": [], "failed": []}
    if not base:
        return [], report
    if course is None:
        course = load_course() if pages is None else {"pages": pages, "toc": {}, "news": []}
    fetch_docs = fetch_docs or (lambda docs: download_docs(docs, max_bytes=PDF_MAX_BYTES))
    mine = coursework.my_language()
    units = content_units(course, mine)
    names = {c["org_unit_id"]: c["name"] for c in cdp.courses()}
    report["courses"] = len({u["ou"] for u in units})
    report["parts"] = len(units)
    try:
        empty = set(json.loads(_empty_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        empty = set()
    units = [u for u in units if u["key"] not in empty]

    # Is the service there at all? Seen 30 Nov 2026: a DNS outage, and the first full
    # reading downloaded 190 documents for half an hour only to fail on every part.
    try:
        if _req_retry(f"{base}/health")[0] != 200:
            raise OSError("service not answering")
    except (OSError, ValueError) as e:
        report["failed"].append({"course": "", "part": "", "why": f"summary service unreachable: {str(e)[:120]}"})
        return [], report

    def look(u):
        try:
            s, j = _req_retry(f"{base}/extract?key={u['key']}")
            return j if s == 200 else None
        except (OSError, ValueError):
            return None
    with ThreadPoolExecutor(PARALLEL_READS) as ex:
        hits = list(ex.map(look, units))
    results, todo = [], []
    for u, j in zip(units, hits):
        if j is not None:
            results.append((u, j))
        else:
            todo.append(u)
    report["cached"] = len(results)
    report["left"] = max(0, len(todo) - budget)
    todo = todo[:budget]

    # The documents those parts need, through the signed-in browser. Only this holds
    # the browser; the reading itself (minutes, the first time) runs without it, so a
    # Report pressed meanwhile is not stuck behind it.
    need = [(u, it) for u in todo for it in u["items"] if it.get("ext")]
    blobs = {}
    if need:
        with (lock or contextlib.nullcontext()):
            for i in range(0, len(need), 8):
                batch = need[i:i + 8]
                try:
                    got = fetch_docs([{"path": it["path"], "title": it["title"]} for _, it in batch])
                except Exception:                                # noqa: BLE001
                    got = [None] * len(batch)
                for (u, it), b in zip(batch, got):
                    blobs[(u["key"], it["id"])] = b
                if i == 0 and len(batch) >= 3 and all(b is None for b in got):
                    break   # nothing comes down at all: the session has lapsed — stop here
        if all(b is None for b in blobs.values()):
            report["failed"].append({"course": "", "part": "", "why":
                                     "Brightspace documents could not be downloaded — the sign-in may have expired"})

    known = {}
    for t in db.get("tasks", []):
        if t.get("status") not in ("done", "dropped") and not str(t.get("source_key", "")).startswith("page:"):
            known.setdefault(str(t.get("source_unit")), []).append(t["title"])
    day = today or date.today().isoformat()

    def read(u):
        texts, tickets = [], []
        if any(it.get("ext") and blobs.get((u["key"], it["id"])) is None for it in u["items"]):
            # A document did not come down. Reading the rest would store an incomplete
            # reading under this key for good — try the whole part again next time.
            return u, None, "a document could not be downloaded"
        for it in u["items"]:
            if not it.get("ext"):
                texts.append({"title": it["title"], "path": it["path"], "text": it["text"]})
                continue
            got = doc_payload(it, blobs.get((u["key"], it["id"])))
            if not got:
                continue
            if got[0] == "text":
                texts.append({"title": it["title"], "path": f"{it['where']} / {it['title']}", "text": got[1]})
            else:
                try:
                    tickets.append({"ticket": upload(base, got[1][0], got[1][1], "application/pdf"),
                                    "name": it["title"][:120]})
                except (OSError, RuntimeError, ValueError):
                    pass
        if not texts and not tickets:
            return u, None, "empty"
        body = {"key": u["key"], "course": names.get(u["ou"], ""), "today": day,
                "known": known.get(u["ou"], [])[:150], "pages": texts, "tickets": tickets}
        try:
            s, j = _req_retry(f"{base}/extract", json.dumps(body).encode("utf-8"),
                              {"content-type": "application/json"}, "POST")
        except (OSError, ValueError) as e:
            return u, None, str(e)[:160]
        return (u, j, None) if s == 200 else (u, None, j.get("error") or f"HTTP {s}")

    with ThreadPoolExecutor(PARALLEL_READS) as ex:
        for u, j, err in ex.map(read, todo):
            if err == "empty":
                empty.add(u["key"])                      # nothing readable: do not retry
            elif err == "a document could not be downloaded":
                report["left"] += 1                      # again at the next check
            elif err:
                report["failed"].append({"course": names.get(u["ou"], u["ou"]), "part": u["name"], "why": err})
            else:
                results.append((u, j))
                report["new"] += 1
    try:
        _empty_path().parent.mkdir(parents=True, exist_ok=True)
        tmp = _empty_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(empty)[-5000:]), encoding="utf-8")
        tmp.replace(_empty_path())
    except OSError:
        pass
    new_ous = {u["ou"] for u in todo}
    for ou in sorted({u["ou"] for u in units}):
        (report["read"] if ou in new_ous else report["stored"]).append(names.get(ou, ou))

    # One list across all courses: the Come Back Day is announced in the module course
    # and in the placement course, and is still one day.
    out, seen = [], [k for ks in known.values() for k in ks]
    for u, j in results:
        for x in j.get("tasks") or []:
            if any(_same(x["title"], k) for k in seen):
                continue                                  # tracked already, or found twice
            if coursework.for_other_language(x["title"], x.get("source", ""), mine):
                continue
            seen.append(x["title"])
            out.append(_page_task(x, u["ou"], names.get(u["ou"], ""), cdp.base_url(), u))
    return out, report


def _page_task(x, ou, course, bs_base, unit=None):
    from datetime import datetime, timedelta             # noqa: PLC0415
    import coursework                                    # noqa: PLC0415
    due = x.get("due") or None
    if due and len(due) == 10:
        due += "T23:59"
    steps = [s for s in x.get("steps") or [] if s.strip()]
    text = "\n".join([x.get("summary", "").strip()] + ([""] + [f"{i}. {s}" for i, s in enumerate(steps, 1)] if steps else []))
    old = bool(due) and datetime.fromisoformat(due) < datetime.now() - timedelta(days=coursework.OLD_AFTER_DAYS)
    news = bool(unit) and unit.get("name") == "Announcements"
    return {
        "source_key": f"page:{ou}:{coursework._slug(x['title'])}",
        "id": f"{coursework._slug(x['title'])}-pg{ou}",
        "title": x["title"],
        "type": "from announcement" if news else "from course page",
        "due": due,
        "auto": True,
        "source_unit": str(ou),
        "course": course,
        "source_url": (f"{bs_base}/d2l/lms/news/main.d2l?ou={ou}" if news else
                       f"{bs_base}/d2l/le/lessons/{ou}/units/{unit['module']}" if unit and unit.get("module") else
                       f"{bs_base}/d2l/le/content/{ou}/Home"),
        "where": (unit or {}).get("name") or "",
        "description": "",
        "instructions": text.strip(),
        "instructions_source": (f"AI reading (Claude Opus 5.5) of “{x.get('source', '')}”"
                                + (f" in {unit['name']}" if unit and not news else "")
                                + " — check it in Brightspace"),
        "deliverables": [], "requirements": [], "resources": [],
        "old_homework": old,
    }


# ---------------------------------------------------------------- reading Teams

TEAMS_COURSE = "Microsoft Teams: the student's class channels and group chats"
TEAMS_EVERY_HOURS = 6     # chats change all day; reading them on every check would cost a lot


def _seen_path():
    import paths                                         # noqa: PLC0415
    return paths.HOME / "data" / "teams_seen.json"


def _load_seen() -> dict:
    try:
        return json.loads(_seen_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_seen(seen: dict):
    f = _seen_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)


def teams_pages(convs, seen_ids):
    """The messages not read before, as 'pages' for the service: one per conversation,
    cut at 8000 characters (what the service reads of one page)."""
    pages, ids = [], []
    for c in convs:
        new = [m for m in c["messages"] if m["id"] and m["id"] not in seen_ids]
        if not new:
            continue
        where = {"topic": "class channel", "space": "team General channel"}.get(c["kind"], "group chat")
        chunk, n = [], 1
        for m in new:
            ids.append(m["id"])
            block = f"[{(m.get('time') or '')[:10]}] " + (f"{m['subject']}\n" if m.get("subject") else "") + m["text"]
            if chunk and sum(len(b) for b in chunk) + len(block) > 7800:
                pages.append({"title": c["topic"], "path": f"Teams / {where} / {c['topic']}" + (f" ({n})" if n > 1 else ""),
                              "text": "\n\n".join(chunk)})
                chunk, n = [], n + 1
            chunk.append(block[:7800])
        pages.append({"title": c["topic"], "path": f"Teams / {where} / {c['topic']}" + (f" ({n})" if n > 1 else ""),
                      "text": "\n\n".join(chunk)})
    return pages, ids


def teams_tasks_for(db, convs=None, base=None, today=None, now=None, force=False, lock=None):
    """Tasks the service finds in Teams posts that have not been read yet.
    Returns (tasks, report). The report carries 'seen' — the message ids to remember once
    the tasks are saved, so a crash in between means reading them again, not losing them."""
    from datetime import date, datetime, timedelta       # noqa: PLC0415
    import coursework                                    # noqa: PLC0415
    import teams                                         # noqa: PLC0415
    report = {"read": 0, "stored": False, "failed": None, "skipped": None}
    base = base if base is not None else service_url()
    if not base:
        report["skipped"] = "no service"
        return [], report
    if convs is None and not teams.enabled():
        report["skipped"] = "Teams is off"
        return [], report
    seen = _load_seen()
    now = now or datetime.now()
    last = seen.get("read_at")
    if not force and convs is None and last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(hours=TEAMS_EVERY_HOURS):
                report["skipped"] = "read recently"
                return [], report
        except ValueError:
            pass
    if convs is None:
        import contextlib                                # noqa: PLC0415
        with (lock or contextlib.nullcontext()):
            r = teams.fetch_messages()
        if not r.get("ok"):
            report["failed"] = r.get("message") or r.get("reason")
            return [], report
        convs = r["conversations"]
    seen_ids = set(seen.get("ids") or [])
    pages, ids = teams_pages(convs, seen_ids)
    report["read"] = len(ids)
    new_seen = {"read_at": now.isoformat(timespec="seconds"),
                "ids": sorted(seen_ids | set(ids))[-3000:]}
    if not pages:
        report["seen"] = new_seen
        return [], report
    mine = coursework.my_language()
    note = (f"The student takes {mine} as their foreign language. Leave out anything meant only "
            f"for other language groups.") if mine else ""
    key = hashlib.sha256("\n".join(["teams", note] + sorted(ids)).encode("utf-8")).hexdigest()
    open_titles = [t["title"] for t in db.get("tasks", []) if t.get("status") not in ("done", "dropped")]
    try:
        s, j = _req(f"{base}/extract?key={key}")
        if s == 200:
            report["stored"] = True
        else:
            body = {"key": key, "course": TEAMS_COURSE, "today": today or date.today().isoformat(),
                    "known": open_titles[:150], "note": note, "pages": pages}
            s, j = _req(f"{base}/extract", json.dumps(body).encode("utf-8"),
                        {"content-type": "application/json"}, "POST")
            if s != 200:
                report["failed"] = j.get("error") or f"HTTP {s}"
                return [], report
    except (OSError, ValueError) as e:
        report["failed"] = str(e)[:160]
        return [], report
    out = []
    for x in j.get("tasks") or []:
        if any(_same(x["title"], k) for k in open_titles):
            continue
        if coursework.for_other_language(x["title"], x.get("source", ""), mine):
            continue
        t = _page_task(x, "teams", "Teams", cdp.base_url())
        slug = coursework._slug(x["title"])
        t.update(source_key=f"teams:{slug}", id=f"{slug}-teams", type="from Teams",
                 source_unit="teams", source_url="https://teams.microsoft.com/v2/",
                 instructions_source=f"AI reading (Claude Opus 5.5) of Teams posts in “{x.get('source', '')}” — check Teams")
        out.append(t)
    report["seen"] = new_seen
    return out, report


def apply(t, key, b):
    t["brief_key"] = key
    t["brief"] = {k: b.get(k) for k in ("summary", "steps", "watch_out", "hand_in", "made", "model")}
    t["instructions"] = format_brief(b)
    names = ", ".join(b.get("sources") or [d.get("title", "") for d in t.get("brief_docs") or []])
    t["instructions_source"] = f"AI summary by Claude Opus 5.5 of: {names} — check the documents before handing in"
