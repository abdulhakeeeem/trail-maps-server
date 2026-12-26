"""Live location sharing for the app: friends in one group see each other's position and route.

No accounts. A group is a long random id made by the app and sent as a link; whoever has the link can join.
Each phone also makes its own random member id, which works as its write key and is never shown to others.
Data is deleted 24 hours after a member last sent anything.

  POST /live/<room>/<member>      {"name": "...", "points": [[t_ms, lat, lon, acc, speed, bearing], ...], "ended": false}
  GET  /live/<room>/data?after=N  -> {"cursor": N2, "members": [{"id", "name", "ended", "updated", "points": [...]}], "plan": ...}
  POST /live/<room>/<member>/plan {"key": "...", "rev": 7, "meet": {"lat", "lon", "name"}, "trail": {"id", "key", "name", "km"}}
  GET  /live/<room>               -> redirect to the app on Google Play (someone tapped the link without the app)

"plan" is one meeting point and one shared trail for the whole group, or null; old apps ignore it. Only the phone
that started the group can set it: the group id is the hash of a key that phone keeps, so no account is needed.
"rev" goes up with every change (0 is the empty plan a new group starts with). A plan with a lower number than the
one here was held up on a weak signal: it is answered with 200 like any other and changes nothing.
The plan is deleted with the group. For a group trail this server holds the trail's key as long as the plan exists.

Shared trails (a saved trip sent to friends; only the app can open it):
  POST   /live/t/<id>/<owner>  {"name": "...", "end": [lat, lon], "km": 42.1, "data": "<base64url>"}
  DELETE /live/t/<id>/<owner>  -> the owner turns the link off
  GET    /live/t/<id>/data     -> {"data": "...", "name": "...", "created": ms} for the app
  GET    /live/t/<id>          -> a page with the end point only, for browsers without the app
"data" is the trail locked by the app (AES-GCM). The key is only in the link after "#", which browsers never
send, so this server cannot read the trail (except one chosen for a live group, see "plan"). Name, end point and length are plain so the page can show them.
Trails are deleted 90 days after they were shared.

Coolify may strip the "/live" path before passing the request on, so both forms are accepted.
Standard library only.
"""
import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import sqlite3
from entitlements import entitlement
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = os.environ.get("LIVE_DB", "/livedata/live.sqlite")
# Public pages the app stores ask for: https://<host>/live/privacy and https://<host>/live/support
def _page(name: str) -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".html")
    if not os.path.exists(path):
        return "Page unavailable."
    with open(path, encoding="utf-8") as file:
        return file.read()


PAGES = {name: _page(name) for name in ("privacy", "support")}
PLAY_URL = os.environ.get("PLAY_URL", "https://play.google.com/store/apps/details?id=com.aljarra.app")
ASSETLINKS = os.environ.get("ASSETLINKS", "")  # Android App Links file, so links open the app directly
# iPhone version of the same thing (Universal Links). It tells iPhones which links open the app: a group invite
# (/live/<group>) and a shared trail (/live/t/<id>). The pages and the app's own calls stay in the browser.
# The first line that fits a link decides, and "*" also stands for "/". Set AASA only to replace this file whole.
APPLE_APP = os.environ.get("APPLE_APP", "") or "8S76Q2TMQJ.com.aljarra.app"
AASA = os.environ.get("AASA", "") or json.dumps({"applinks": {"details": [{"appIDs": [APPLE_APP], "components": [
    {"/": "/live/t/*/*", "exclude": True}, {"/": "/live/t/*"},
    {"/": "/live/privacy", "exclude": True}, {"/": "/live/support", "exclude": True},
    {"/": "/live/health", "exclude": True}, {"/": "/live/premium/*", "exclude": True}, {"/": "/live/*/*", "exclude": True},
    {"/": "/live/*"},
]}]}}, separators=(",", ":"))
APP_STORE_URL = os.environ.get("APP_STORE_URL", "")
TRAIL_KEEP_MS = 90 * 24 * 3600 * 1000
MAX_TRAIL_BODY = 6 * 1024 * 1024
MAX_TRAILS = 50000
KEEP_MS = 24 * 3600 * 1000
MAX_BODY = 512 * 1024
MAX_PLAN_BODY = 4096
MAX_POINTS_PER_POST = 2000
MAX_POINTS_PER_MEMBER = 20000
MAX_MEMBERS = 20
MAX_POINTS_PER_REPLY = 5000
ID = re.compile(r"^[A-Za-z0-9_-]{22,64}$")


def now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.last_cleanup = 0
        with self.lock:
            self.db.executescript(
                """
                pragma journal_mode=wal;
                create table if not exists members(
                    room text, member text, name text, ended integer, updated integer,
                    primary key(room, member));
                create table if not exists points(
                    seq integer primary key autoincrement, room text, member text,
                    t integer, lat real, lon real, acc real, spd real, brg real);
                create index if not exists points_room on points(room, seq);
                create index if not exists points_member on points(room, member, seq);
                create table if not exists trails(
                    id text primary key, owner text, name text, end_lat real, end_lon real, km real,
                    data text, created integer);
                create table if not exists plans(
                    room text primary key, leader text, rev integer, data text, updated integer);
                """
            )

    def post(self, room: str, member: str, name: str, points: list, ended: bool, now: int) -> str | None:
        """Stores one update. Returns an error text, or None when stored."""
        with self.lock:
            self._cleanup(now)
            known = self.db.execute("select 1 from members where room=? and member=?", (room, member)).fetchone()
            if not known:
                count = self.db.execute("select count(*) from members where room=? and ended=0", (room,)).fetchone()[0]
                if count >= MAX_MEMBERS:
                    return "group is full"
            self.db.execute(
                "insert into members values(?,?,?,?,?) on conflict(room, member) "
                "do update set name=excluded.name, ended=excluded.ended, updated=excluded.updated",
                (room, member, name, int(ended), now),
            )
            self.db.executemany(
                "insert into points(room, member, t, lat, lon, acc, spd, brg) values(?,?,?,?,?,?,?,?)",
                [(room, member, *p) for p in points],
            )
            # Keep only the newest points of a member, so one phone cannot fill the disk.
            self.db.execute(
                "delete from points where room=? and member=? and seq <= ("
                "select seq from points where room=? and member=? order by seq desc limit 1 offset ?)",
                (room, member, room, member, MAX_POINTS_PER_MEMBER),
            )
            self.db.commit()
            return None

    def read(self, room: str, after: int, now: int) -> dict:
        with self.lock:
            self._cleanup(now)
            rows = self.db.execute(
                "select seq, member, t, lat, lon, acc, spd, brg from points where room=? and seq>? order by seq limit ?",
                (room, after, MAX_POINTS_PER_REPLY),
            ).fetchall()
            members = self.db.execute("select member, name, ended, updated from members where room=?", (room,)).fetchall()
            plan = self.db.execute("select leader, rev, data from plans where room=?", (room,)).fetchone()
            newest = [] if len(rows) < MAX_POINTS_PER_REPLY else self.db.execute(
                "select p.seq, m.member, p.t, p.lat, p.lon, p.acc, p.spd, p.brg from members m join points p on p.seq=("
                "select max(seq) from points where room=m.room and member=m.member) where m.room=?",
                (room,),
            ).fetchall()
        by_member = {m[0]: {"id": public_id(m[0]), "name": m[1], "ended": bool(m[2]), "updated": m[3], "points": []} for m in members}
        for seq, member, *point in rows:
            if member in by_member:
                by_member[member]["points"].append(point)
        cursor = rows[-1][0] if rows else after
        # A long group comes in several pages: send where everyone is now with each, not only hours-old points.
        for seq, member, *point in newest:
            if seq > cursor:
                by_member[member]["points"].append(point)
        plan = {"leader": plan[0], "rev": plan[1], **json.loads(plan[2])} if plan else None
        return {"cursor": cursor, "members": list(by_member.values()), "plan": plan}

    def put_plan(self, room: str, member: str, rev: int, plan: dict, now: int):
        """Stores the group's meeting point and trail in place of the ones before, unless those are newer."""
        with self.lock:
            self._cleanup(now)
            self.db.execute(
                "insert into plans values(?,?,?,?,?) on conflict(room) do update set leader=excluded.leader, "
                "rev=excluded.rev, data=excluded.data, updated=excluded.updated where excluded.rev >= plans.rev",
                (room, public_id(member), rev, json.dumps(plan), now),
            )
            self.db.commit()

    def put_trail(self, tid: str, owner: str, name: str, end: tuple, km: float, data: str, now: int) -> str | None:
        """Stores a shared trail. Returns an error text, or None when stored."""
        owner_hash = hashlib.sha256(owner.encode()).hexdigest()
        with self.lock:
            self._cleanup(now)
            row = self.db.execute("select owner from trails where id=?", (tid,)).fetchone()
            if row and row[0] != owner_hash:
                return "taken"
            if not row and self.db.execute("select count(*) from trails").fetchone()[0] >= MAX_TRAILS:
                return "full"
            self.db.execute(
                "insert or replace into trails values(?,?,?,?,?,?,?,?)",
                (tid, owner_hash, name, end[0], end[1], km, data, now),
            )
            self.db.commit()
            return None

    def get_trail(self, tid: str, now: int):
        with self.lock:
            self._cleanup(now)
            return self.db.execute(
                "select name, end_lat, end_lon, km, data, created from trails where id=?", (tid,)
            ).fetchone()

    def delete_trail(self, tid: str, owner: str) -> bool:
        owner_hash = hashlib.sha256(owner.encode()).hexdigest()
        with self.lock:
            gone = self.db.execute("delete from trails where id=? and owner=?", (tid, owner_hash)).rowcount
            self.db.commit()
            return gone > 0

    def _cleanup(self, now: int):
        if now - self.last_cleanup < 10 * 60 * 1000:
            return
        self.last_cleanup = now
        old = now - KEEP_MS
        self.db.execute(
            "delete from points where exists (select 1 from members m where m.room=points.room "
            "and m.member=points.member and m.updated < ?)",
            (old,),
        )
        self.db.execute("delete from members where updated < ?", (old,))
        self.db.execute(
            "delete from plans where updated <= ? and not exists (select 1 from members where members.room = plans.room)",
            (old,),
        )
        self.db.execute("delete from trails where created < ?", (now - TRAIL_KEEP_MS,))
        self.db.commit()


def public_id(member: str) -> str:
    """Others see this short id, never the member id itself (which lets a phone write)."""
    return hashlib.sha256(member.encode()).hexdigest()[:12]


def room_of(key: str) -> str:
    """The id of the group started with this leader key."""
    return base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()[:18]).decode()


def is_number(v) -> bool:
    # json.loads accepts NaN/Infinity, which the phones' JSON parser rejects; bools are ints in Python.
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


NAME_JUNK = re.compile("[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def clean_name(name) -> str | None:
    """Drops control and text-direction characters; None when nothing usable is left."""
    if not isinstance(name, str) or len(name) > 40:
        return None
    return NAME_JUNK.sub("", name).strip() or None


def clean_points(raw, now: int) -> list | None:
    """Checks the points a phone sent. Returns None when anything is off."""
    if not isinstance(raw, list) or len(raw) > MAX_POINTS_PER_POST:
        return None
    out = []
    for p in raw:
        if not isinstance(p, list) or len(p) != 6:
            return None
        t, lat, lon, acc, spd, brg = p
        if not isinstance(t, int) or not (now - 48 * 3600 * 1000 <= t <= now + 10 * 60 * 1000):
            return None
        if not all(is_number(v) for v in (lat, lon)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        extras = []
        for v in (acc, spd, brg):
            if v is not None and not is_number(v):
                return None
            extras.append(v)
        out.append([t, float(lat), float(lon), *extras])
    return out


DATA = re.compile(r"^[A-Za-z0-9_-]{16,}$")


def clean_trail(body) -> tuple | None:
    """(name, (lat, lon), km, data) from a shared-trail upload, or None when it is not usable."""
    if not isinstance(body, dict):
        return None
    name = clean_trail_name(body.get("name"))
    end, km, data = body.get("end"), body.get("km"), body.get("data")
    if name is None or not isinstance(end, list) or len(end) != 2 or not all(is_number(v) for v in end):
        return None
    if not (-90 <= end[0] <= 90 and -180 <= end[1] <= 180):
        return None
    if not is_number(km) or not (0 <= km < 100000):
        return None
    if not isinstance(data, str) or not DATA.match(data):
        return None
    return name, (float(end[0]), float(end[1])), float(km), data


def clean_trail_name(name) -> str | None:
    if not isinstance(name, str) or len(name) > 80:
        return None
    return NAME_JUNK.sub("", name).strip() or None


TRAIL_KEY = re.compile("[A-Za-z0-9_-]{43}")


def between(v, low: float, high: float) -> bool:
    # NaN and Infinity fail the comparison, and a number too long for a float cannot raise.
    return isinstance(v, (int, float)) and not isinstance(v, bool) and low <= v <= high


def clean_plan(body: dict) -> dict | None:
    """The meeting point and trail a leader sent (either may be null), or None when anything is off."""
    meet, trail = body.get("meet"), body.get("trail")
    if meet is not None:
        name = meet.get("name", "") if isinstance(meet, dict) else None
        if not isinstance(name, str) or len(name) > 40:
            return None
        if not between(meet.get("lat"), -90, 90) or not between(meet.get("lon"), -180, 180):
            return None
        meet = {"lat": float(meet["lat"]), "lon": float(meet["lon"]), "name": NAME_JUNK.sub("", name).strip()}
    if trail is not None:
        name = clean_trail_name(trail.get("name")) if isinstance(trail, dict) else None
        if name is None or not between(trail.get("km"), 0, 99999.999):
            return None
        tid, key = trail.get("id"), trail.get("key")
        if not isinstance(tid, str) or not ID.fullmatch(tid) or not isinstance(key, str) or not TRAIL_KEY.fullmatch(key):
            return None
        trail = {"id": tid, "key": key, "name": name, "km": float(trail["km"])}
    return {"meet": meet, "trail": trail}


def apple_device(agent: str) -> bool:
    """True for a browser on an iPhone or iPad, by what the browser says about itself."""
    return any(word in agent for word in ("iPhone", "iPad", "iPod"))


def invite_page() -> str:
    """What an iPhone's browser shows for a group invite: how to join in the app, and the link to copy."""
    store = (
        f'<a class="b grey" href="{html.escape(APP_STORE_URL)}">الجرّة على App Store · Aljarra on the App Store</a>'
        if APP_STORE_URL else ""
    )
    return f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>الجرّة: دعوة إلى رحلة مباشرة</title>
<meta property="og:title" content="تابع رحلتي مباشرة في الجرّة">
<meta property="og:description" content="تفتح في تطبيق الجرّة · Opens in the Aljarra app">
<meta name="robots" content="noindex">
<style>
body{{margin:0;background:#f4f1ec;color:#1d1a16;font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif}}
.c{{background:#fff;border-radius:18px;margin:16px auto;max-width:440px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,.08)}}
h1{{font-size:22px;margin:0 0 6px}} p{{color:#666;margin:0 0 12px;line-height:1.6}}
.b{{display:block;width:100%;box-sizing:border-box;text-align:center;padding:14px;border:0;border-radius:26px;margin-top:10px;font:inherit;font-weight:700;text-decoration:none}}
.dark{{background:#1d1a16;color:#fff}} .grey{{background:#eee;color:#222}}
</style></head><body>
<div class="c"><h1>دعوة إلى رحلة مباشرة · A live trip invite</h1>
<p>افتح تطبيق الجرّة، اضغط زر المجموعة على الخريطة، ثم الصق هذا الرابط.<br>
Open the Aljarra app, tap the group button on the map, then paste this link.</p>
<button class="b dark" onclick="navigator.clipboard.writeText(location.href).then(()=>this.textContent='تم النسخ · Copied')">نسخ الرابط · Copy the link</button>{store}</div>
</body></html>"""


def trail_page(name: str, lat: float, lon: float, km: float, apple: bool = False) -> str:
    """What a browser shows for a trail link: the end point only, and where to get the app.
    On an iPhone (apple) there is no Google Play: it shows how to open the link in the app instead."""
    title = html.escape(name)
    point = f"{lat:.6f},{lon:.6f}"
    store = (
        f'<a class="b dark" href="{html.escape(APP_STORE_URL)}">Aljarra on the App Store · الجرّة على App Store</a>'
        if APP_STORE_URL else ""
    )
    if apple:
        # location.href keeps the key after "#", which this server never sees.
        first = """<p>لفتحها: انسخ الرابط، ثم افتح الجرّة ← الرحلات ← فتح رابط رحلة.<br>
<bdi>To open it: copy the link, then open Aljarra → Trips → Open a trail link.</bdi></p>
<button class="b dark" onclick="navigator.clipboard.writeText(location.href).then(()=>this.textContent='تم النسخ · Copied')">نسخ الرابط · Copy the link</button>"""
    else:
        first = f'<a class="b dark" href="{html.escape(PLAY_URL)}">حمّل الجرّة من Google Play · Get it on Google Play</a>'
    return f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>جرّة: {title}</title>
<meta property="og:title" content="جرّة: {title} · {km:.0f} كم">
<meta property="og:description" content="تفتح في تطبيق الجرّة · Opens in the Aljarra app">
<meta name="robots" content="noindex">
<style>
body{{margin:0;background:#f4f1ec;color:#1d1a16;font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif}}
.c{{background:#fff;border-radius:18px;margin:16px auto;max-width:440px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,.08)}}
h1{{font-size:22px;margin:0 0 6px}} h2{{font-size:18px;margin:0 0 6px}} p{{color:#666;margin:0 0 12px;line-height:1.6}}
.b{{display:block;width:100%;box-sizing:border-box;text-align:center;padding:14px;border:0;border-radius:26px;margin-top:10px;font:inherit;font-weight:700;text-decoration:none}}
.dark{{background:#1d1a16;color:#fff}} .blue{{background:#e8f0fe;color:#1a56c8}} .grey{{background:#eee;color:#222}}
.pt{{direction:ltr;text-align:center;font-family:monospace;color:#444}}
</style></head><body>
<div class="c"><h1>جرّة: {title}</h1><p>الجرة كاملة تفتح في تطبيق الجرّة فقط.<br><bdi>The full trail opens only in the Aljarra app.</bdi></p>
{first}{store}</div>
<div class="c"><h2>📍 نقطة النهاية · End point</h2><p class="pt">{point}</p>
<a class="b blue" href="https://www.google.com/maps/search/?api=1&amp;query={point}">افتح في خرائط قوقل · Google Maps</a>
<a class="b grey" href="https://maps.apple.com/?q={point}&amp;ll={point}">افتح في خرائط أبل · Apple Maps</a></div>
</body></html>"""


STORE: Store | None = None


class Handler(BaseHTTPRequestHandler):
    server_version = "live"
    timeout = 15  # a client that sends its request slowly is dropped instead of holding a thread

    def _parts(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts and parts[0] == "live":
            parts = parts[1:]
        return parts, parse_qs(url.query)

    def _json(self, code: int, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, code: int, data: bytes, kind: str):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parts, query = self._parts()
        # Coolify strips the route path, so the iPhone's file may arrive as "/": the proxy then says which path it cut.
        cut = self.headers.get("X-Forwarded-Prefix") or ""
        if parts in ([".well-known", "apple-app-site-association"], ["apple-app-site-association"]) or (
            not parts and cut.endswith("apple-app-site-association")
        ):
            return self._bytes(200, AASA.encode(), "application/json")
        if len(parts) in (2, 3) and parts[0] == "t" and ID.match(parts[1]):
            if len(parts) == 3 and parts[2] != "data":
                return self._json(404, {"error": "not found"})
            row = STORE.get_trail(parts[1], now_ms())
            if len(parts) == 3:
                if not row:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"name": row[0], "data": row[4], "created": row[5]})
            if not row:
                page = "<!DOCTYPE html><meta charset=utf-8><p>هذي الجرة انتهت أو أوقفها صاحبها. This trail link has ended.</p>"
                return self._bytes(404, page.encode(), "text/html; charset=utf-8")
            apple = apple_device(self.headers.get("User-Agent") or "")
            return self._bytes(200, trail_page(row[0], row[1], row[2], row[3], apple).encode(), "text/html; charset=utf-8")
        # Coolify strips the route path, so /.well-known/assetlinks.json may arrive here as "/".
        if parts in ([], [".well-known", "assetlinks.json"]) and ASSETLINKS:
            data = ASSETLINKS.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if parts == ["health"]:
            return self._json(200, {"ok": True})
        if len(parts) == 1 and parts[0] in PAGES:
            data = PAGES[parts[0]].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if len(parts) == 2 and parts[1] == "data" and ID.match(parts[0]):
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                return self._json(400, {"error": "bad after"})
            return self._json(200, STORE.read(parts[0], after, now_ms()))
        if len(parts) == 1 and ID.match(parts[0]):
            # One invite link for every phone. With the app installed the phone opens it and never comes here.
            # Without it: an iPhone gets the steps to join (and the App Store, once the app is there);
            # every other phone goes to Google Play.
            if apple_device(self.headers.get("User-Agent") or ""):
                return self._bytes(200, invite_page().encode(), "text/html; charset=utf-8")
            self.send_response(302)
            self.send_header("Location", PLAY_URL)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(404, {"error": "not found"})

    def do_DELETE(self):
        parts, _ = self._parts()
        if len(parts) == 3 and parts[0] == "t" and ID.match(parts[1]) and ID.match(parts[2]):
            if STORE.delete_trail(parts[1], parts[2]):
                return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})

    def _post_trail(self, tid: str, owner: str):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if length <= 0 or length > MAX_TRAIL_BODY:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "bad json"})
        trail = clean_trail(body)
        if trail is None:
            return self._json(400, {"error": "bad trail"})
        error = STORE.put_trail(tid, owner, *trail, now_ms())
        if error:
            return self._json(403 if error == "taken" else 507, {"error": error})
        self._json(200, {"ok": True})

    def _post_plan(self, room: str, member: str):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if length <= 0 or length > MAX_PLAN_BODY:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            return self._json(400, {"error": "bad json"})
        key = body.get("key") if isinstance(body, dict) else None
        if not isinstance(key, str) or not ID.fullmatch(key) or not hmac.compare_digest(room_of(key), room):
            return self._json(403, {"error": "not the leader"})
        plan, rev = clean_plan(body), body.get("rev")
        # Up to 2^53, the largest whole number every phone's JSON reader keeps exact.
        if plan is None or type(rev) is not int or not 0 <= rev <= 2 ** 53:
            return self._json(400, {"error": "bad plan"})
        STORE.put_plan(room, member, rev, plan, now_ms())
        self._json(200, {"ok": True})

    def _post_entitlement(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 4096:
                return self._json(413, {"error": "invalid length"})
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "invalid json"})
        return self._json(*entitlement(body, now_ms()))

    def do_POST(self):
        parts, _ = self._parts()
        if parts == ["premium", "verify"]:
            return self._post_entitlement()
        if len(parts) == 3 and parts[0] == "t" and ID.match(parts[1]) and ID.match(parts[2]):
            return self._post_trail(parts[1], parts[2])
        if len(parts) == 3 and parts[2] == "plan" and ID.match(parts[0]) and ID.match(parts[1]):
            return self._post_plan(parts[0], parts[1])
        if len(parts) != 2 or not ID.match(parts[0]) or not ID.match(parts[1]):
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "bad json"})
        now = now_ms()
        name = clean_name(body.get("name")) if isinstance(body, dict) else None
        points = clean_points(body.get("points", []), now) if isinstance(body, dict) else None
        if name is None or points is None:
            return self._json(400, {"error": "bad update"})
        error = STORE.post(parts[0], parts[1], name, points, bool(body.get("ended")), now)
        if error:
            return self._json(403, {"error": error})
        self._json(200, {"ok": True})

    def log_message(self, *_):
        pass  # No access log: it would keep group links and addresses on disk.


def main():
    global STORE
    STORE = Store(DB_PATH)
    port = int(os.environ.get("PORT", "8090"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
