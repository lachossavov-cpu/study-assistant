#!/usr/bin/env python3
"""Read the timetable from Microsoft Teams, through the same signed-in browser profile.

  python tools/teams.py            # fetch the next two weeks, store them
  python tools/teams.py --dry-run  # look, store nothing
  python tools/teams.py --json

How it gets in, and where the line is drawn. The profile that is signed in to Brightspace
is signed in to Microsoft as well, so opening Teams there needs no second login. The
Teams page keeps a Microsoft Graph token; the script below runs INSIDE that page, uses
the token for one read-only request, and hands back the events.

That token can do far more than read a calendar — it can send mail and write files. So:
  * it never leaves the page. Python receives events, never the token, and nothing here
    logs, stores or returns it.
  * exactly one kind of call is made, a GET on the calendar. There is no code path that
    writes, sends or deletes anything, and none should be added to this file.
  * only the fields the dashboard shows are requested: no attendees, no body text.

No Azure app registration and no IT approval — but it leans on how the Teams web client
stores its session, which Microsoft can change without notice. If it stops working, it
fails as "could not read Teams" and the Brightspace side carries on.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cdp                      # noqa: E402
import tasks as tasks_mod       # noqa: E402

TEAMS_URL = "https://teams.microsoft.com/v2/"
HOSTS = ("teams.cloud.microsoft", "teams.microsoft.com")

# Runs in the Teams page. Returns events or a reason — never the token.
CALENDAR_JS = r"""
(async () => {
  const want = 'Calendars.Read';
  let token = null, expires = 0;
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (!/accesstoken/i.test(k)) continue;
      let v; try { v = JSON.parse(localStorage.getItem(k)); } catch (e) { continue; }
      if (!v || !v.secret || !v.target) continue;
      // Which service a session is for is in its own claims (aud). Teams stopped writing
      // "graph.microsoft.com/" in front of the permissions (seen Nov 2026), and matching
      // on that text silently stopped finding any session — the timetable went empty.
      let aud = '';
      try { aud = JSON.parse(atob(v.secret.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).aud || ''; }
      catch (e) { continue; }
      if (!/graph\.microsoft\.com|00000003-0000-0000-c000-000000000000/i.test(aud)) continue;
      if (!v.target.toLowerCase().includes(want.toLowerCase())) continue;
      const exp = Number(v.expiresOn || v.expires_on || 0);
      if (exp > expires) { expires = exp; token = v.secret; }   // the freshest one
    }
  } catch (e) { return JSON.stringify({ok: false, reason: 'storage', message: String(e).slice(0, 120)}); }
  if (!token) return JSON.stringify({ok: false, reason: 'no_token', host: location.host});
  if (expires && expires * 1000 < Date.now())
    return JSON.stringify({ok: false, reason: 'expired', host: location.host});

  const url = 'https://graph.microsoft.com/v1.0/me/calendarView'
    + '?startDateTime=%(START)s&endDateTime=%(END)s'
    + '&$select=id,subject,start,end,location,isCancelled,isAllDay,isOnlineMeeting'
    + '&$orderby=start/dateTime&$top=100';
  let r;
  try {
    r = await fetch(url, {headers: {Authorization: 'Bearer ' + token,
                                    Prefer: 'outlook.timezone="UTC"'}});
  } catch (e) { return JSON.stringify({ok: false, reason: 'network', message: String(e).slice(0, 120)}); }
  token = null;
  if (!r.ok) return JSON.stringify({ok: false, reason: 'graph', status: r.status});
  const j = await r.json();
  return JSON.stringify({ok: true, events: (j.value || []).map(e => ({
    id: e.id, title: e.subject || '',
    start: e.start && e.start.dateTime, end: e.end && e.end.dateTime,
    where: (e.location && e.location.displayName) || '',
    cancelled: !!e.isCancelled, all_day: !!e.isAllDay, online: !!e.isOnlineMeeting
  }))});
})()
"""


# Runs in the Teams page too: class channels and group chats, for the homework and
# announcements that are posted only there (seen: oral exam booking in "Spanish Year 1
# chat", the BCom session schedule in the class channel). Same rules as above — GET only,
# the session never leaves the page. And three more, because these are other people's
# messages:
#   * no 1:1 chats and no meeting chats. Only channels the person follows (Teams leaves the
#     ones they hid — the other classes' channels — out of this list), team General
#     channels, and group chats that have a name.
#   * no names: who wrote a message is never read. E-mail addresses and phone numbers are
#     blanked in the page, before anything comes out.
#   * short messages are dropped ("We are in HA504", "bye"); what is left is mostly what
#     teachers post.
CHATS_JS = r"""
(async () => {
  let token = null, expires = 0;
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (!/accesstoken/i.test(k)) continue;
      let v; try { v = JSON.parse(localStorage.getItem(k)); } catch (e) { continue; }
      if (!v || !v.secret) continue;
      let aud = '';
      try { aud = JSON.parse(atob(v.secret.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).aud || ''; }
      catch (e) { continue; }
      if (aud !== 'https://ic3.teams.office.com') continue;
      const exp = Number(v.expiresOn || v.expires_on || 0);
      if (exp > expires) { expires = exp; token = v.secret; }
    }
  } catch (e) { return JSON.stringify({ok: false, reason: 'storage', message: String(e).slice(0, 120)}); }
  if (!token) return JSON.stringify({ok: false, reason: 'no_token', host: location.host});
  const H = {headers: {Authorization: 'Bearer ' + token}};
  const since = Date.now() - %(DAYS)d * 864e5;
  const clean = h => String(h || '')
    .replace(/<br\s*\/?>|<\/p>|<\/div>|<\/li>|<\/tr>/gi, '\n').replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'")
    .replace(/[\w.+-]+@[\w-]+\.[\w.-]+/g, '[e-mail]')
    .replace(/\+?\d[\d ()-]{7,}\d/g, '[number]')
    .replace(/[ \t]+/g, ' ').replace(/\n(?: ?\n)+/g, '\n').trim();
  const out = [];
  let region = 'emea', list = null;
  for (const r of ['emea', 'amer', 'apac']) {
    const res = await fetch(`${location.origin}/api/chatsvc/${r}/v1/users/ME/conversations?view=msnp24Equivalent&pageSize=100`, H);
    if (res.ok) { region = r; list = (await res.json()).conversations || []; break; }
  }
  if (!list) { token = null; return JSON.stringify({ok: false, reason: 'chats', host: location.host}); }
  for (const c of list) {
    const tp = c.threadProperties || {};
    const topic = tp.topic || tp.spaceThreadTopic || '';
    const kind = tp.threadType || '';
    if (!(kind === 'topic' || kind === 'space' || (kind === 'chat' && topic))) continue;
    const last = Date.parse((c.lastMessage || {}).composetime || '') || 0;
    if (last < since) continue;
    const res = await fetch(`${location.origin}/api/chatsvc/${region}/v1/users/ME/conversations/`
      + `${encodeURIComponent(c.id)}/messages?view=msnp24Equivalent&pageSize=60`, H);
    if (!res.ok) continue;
    const msgs = [];
    for (const m of ((await res.json()).messages || [])) {
      if (!/^(Text|RichText\/Html)$/.test(m.messagetype || '')) continue;
      const t = Date.parse(m.composetime || '') || 0;
      if (t < since) continue;
      const text = clean(m.content);
      const subject = clean((m.properties || {}).subject);
      if ((subject + text).length < %(MIN)d) continue;
      msgs.push({id: String(m.id || ''), time: m.composetime, subject: subject.slice(0, 200),
                 text: text.slice(0, 2500)});
    }
    if (msgs.length) out.push({id: c.id, topic, kind, messages: msgs.reverse()});
  }
  token = null;
  return JSON.stringify({ok: true, conversations: out});
})()
"""


def enabled() -> bool:
    return bool(cdp.cfg("teams", "enabled", default=False))


def _teams_tab(wait=45.0):
    """A tab that has finished landing on Teams, or None.

    Opening Teams goes through login.microsoftonline.com and usually comes back by itself.
    If it does not — an account picker, an MFA prompt — that is for the person to answer
    in the window; nothing here types anything.
    """
    def live():
        return next((t for h in HOSTS if (t := cdp.find(h))), None)
    tab = live()
    if tab:
        # Seen 30 Nov 2026: two Teams tabs in the minimised window, both frozen, and every
        # Teams read failed with a timeout. Keep one that answers, close the rest, and
        # open a fresh one if none does.
        host = next((h for h in HOSTS if h in (tab.get("url") or "")), HOSTS[0])
        tab = cdp.fresh_tab(host, TEAMS_URL, wait=wait)
    if not tab:
        cdp.open_tab(TEAMS_URL)
    end = time.time() + wait
    while time.time() < end:
        tab = live()
        if tab and not any(h in (tab.get("url") or "") for h in cdp.LOGIN_HOSTS):
            return tab
        time.sleep(1.5)
    return None


def to_local(utc_naive: str | None):
    if not utc_naive:
        return None
    try:
        dt = datetime.fromisoformat(utc_naive[:19]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.astimezone().replace(tzinfo=None).isoformat(timespec="minutes")


def fetch(days=14):
    cdp.ensure_session_tab()
    if not cdp.is_up():
        return {"ok": False, "reason": "chrome", "message": "Could not start the browser."}
    tab = _teams_tab()
    if not tab:
        return {"ok": False, "reason": "login",
                "message": "Teams is waiting for a sign-in. Open the sign-in window."}
    now = datetime.now(timezone.utc)
    js = CALENDAR_JS % {"START": now.strftime("%Y-%m-%dT00:00:00Z"),
                        "END": (now + timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")}
    raw = None
    # A page that has only just loaded has not fetched its tokens yet — give it a moment
    # rather than calling a cold start a failure.
    for attempt in range(4):
        tab = _teams_tab(wait=10) or tab
        try:
            raw = cdp.evaluate(tab, js, timeout=40)
        except Exception as e:                                   # noqa: BLE001
            raw = json.dumps({"ok": False, "reason": "evaluate", "message": str(e)[:160]})
        res = json.loads(raw or "{}")
        if res.get("ok") or res.get("reason") not in ("no_token", "expired", "evaluate"):
            break
        time.sleep(4 + 2 * attempt)
    if not res.get("ok"):
        res.setdefault("message", {
            "no_token": "Teams is open but has not signed in yet.",
            "expired": "The Teams session has expired.",
            "graph": f"Microsoft refused the calendar request ({res.get('status')}).",
        }.get(res.get("reason"), "Could not read Teams."))
        return res
    events = []
    for e in res["events"]:
        if e.get("cancelled"):
            continue
        events.append({"id": e["id"], "title": e["title"], "where": e["where"],
                       "start": to_local(e["start"]), "end": to_local(e["end"]),
                       "all_day": e["all_day"], "online": e["online"]})
    return {"ok": True, "events": events}


def fetch_messages(days=30, min_chars=80, mine=None):
    """Recent posts in the person's class channels and named group chats, without names.
    Conversations for another language class are left out (coursework.for_other_language)."""
    import coursework                                    # noqa: PLC0415
    cdp.ensure_session_tab()
    if not cdp.is_up():
        return {"ok": False, "reason": "chrome", "message": "Could not start the browser."}
    tab = _teams_tab()
    if not tab:
        return {"ok": False, "reason": "login",
                "message": "Teams is waiting for a sign-in. Open the sign-in window."}
    js = CHATS_JS % {"DAYS": int(days), "MIN": int(min_chars)}
    res = {}
    for attempt in range(3):
        tab = _teams_tab(wait=10) or tab
        try:
            res = json.loads(cdp.evaluate(tab, js, timeout=120) or "{}")
        except Exception as e:                                   # noqa: BLE001
            res = {"ok": False, "reason": "evaluate", "message": str(e)[:160]}
        if res.get("ok") or res.get("reason") not in ("no_token", "evaluate"):
            break
        time.sleep(4 + 2 * attempt)
    if not res.get("ok"):
        res.setdefault("message", "Could not read the Teams chats.")
        return res
    res["conversations"] = [c for c in res["conversations"]
                            if not coursework.for_other_language(c["topic"], "", mine)]
    return res


def run(dry_run=False, days=14):
    res = fetch(days=days)
    if not res.get("ok") or dry_run:
        return res
    db = tasks_mod.load()
    db["schedule"] = res["events"]
    db["schedule_sync"] = tasks_mod.now()
    tasks_mod.save(db)
    return res


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    r = run(dry_run=a.dry_run)
    if a.json:
        print(json.dumps(r, ensure_ascii=False))
    elif not r.get("ok"):
        print(f"Teams: {r.get('reason')} — {r.get('message')}")
    else:
        print(f"{len(r['events'])} events in the next two weeks")
        for e in r["events"][:12]:
            print(f"  {e['start']}  {e['title'][:60]}  {e['where'][:30]}")
    sys.exit(0 if r.get("ok") else 1)


if __name__ == "__main__":
    main()
