"""Runs the live service on this PC and checks it.  python -m unittest test_live  (inside server/live)"""
import http.client
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

import live

ROOM = "R" * 22
ANNA = "a" * 22
BADR = "b" * 22


class LiveTest(unittest.TestCase):
    def setUp(self):
        live.STORE = live.Store(":memory:")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), live.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, (json.loads(raw) if raw and response.getheader("Content-Type") == "application/json" else None), response

    def page(self, path, headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, response.read().decode(), response

    def send(self, member, name="Anna", points=None, ended=False, prefix="/live"):
        now = live.now_ms()
        points = points if points is not None else [[now, 24.7, 46.6, 5.0, 12.0, 90.0]]
        return self.call("POST", f"{prefix}/{ROOM}/{member}", {"name": name, "points": points, "ended": ended})

    def test_private_invite(self):
        import hashlib
        import tempfile
        import uuid
        from unittest.mock import patch

        code = "a" * 43
        body = {"invite": code, "installation": str(uuid.uuid4())}
        url = "/live/premium/verify"
        with tempfile.TemporaryDirectory(dir=".") as folder, patch.dict("os.environ", {
            "LIVE_DB": folder + "/test.sqlite",
            "PREMIUM_INVITE_HASHES": hashlib.sha256(code.encode()).hexdigest(),
            "FRIEND_HIGHRES_TILES_URL": "https://example.com/{z}/{x}/{y}",
        }):
            for _ in range(2):
                status, result, _ = self.call("POST", url, body)
                self.assertEqual(200, status)
                self.assertTrue(result["complimentary"])
                self.assertTrue(result["mapTiles"])
            self.assertEqual(403, self.call("POST", url, dict(body, installation=str(uuid.uuid4())))[0])
            self.assertEqual(403, self.call("POST", url, dict(body, invite="b"*43))[0])

    def test_purchase_restore_and_expiry(self):
        import entitlements
        from unittest.mock import patch

        item = {"productId": "aljarra_premium", "offerDetails": {"basePlanId": "annual"},
                "expiryTime": "2030-01-01T00:00:00Z"}
        purchase = {"subscriptionState": "SUBSCRIPTION_STATE_ACTIVE", "lineItems": [item]}
        expires = entitlements.subscription_expiry(purchase, 1)
        self.assertGreater(expires, 1)
        self.assertEqual(0, entitlements.subscription_expiry(purchase, expires))
        purchase["subscriptionState"] = "SUBSCRIPTION_STATE_EXPIRED"
        self.assertEqual(0, entitlements.subscription_expiry(purchase, 1))
        with patch("entitlements.verify_play", side_effect=[expires, expires, 0, TimeoutError()]):
            for expected in [expires, expires, 0, None]:
                status, result, _ = self.call("POST", "/premium/verify", {"purchaseToken": "t"*32})
                self.assertEqual(503 if expected is None else 200, status)
                self.assertEqual(expected, result.get("premiumUntil"))
                self.assertNotIn("mapTiles", result)

    def test_friends_see_each_other_and_only_new_points_after_the_cursor(self):
        self.assertEqual(200, self.send(ANNA)[0])
        self.assertEqual(200, self.send(BADR, name="Badr", prefix="")[0])  # Coolify may strip "/live"
        status, body, _ = self.call("GET", f"/live/{ROOM}/data?after=0")
        self.assertEqual(200, status)
        self.assertEqual({"Anna", "Badr"}, {m["name"] for m in body["members"]})
        self.assertTrue(all(len(m["points"]) == 1 for m in body["members"]))
        # The member id is the write key: others only ever see a short public id.
        self.assertNotIn(ANNA, json.dumps(body))
        self.send(ANNA)
        _, later, _ = self.call("GET", f"/{ROOM}/data?after={body['cursor']}")
        anna = next(m for m in later["members"] if m["name"] == "Anna")
        self.assertEqual(1, len(anna["points"]))

    def test_offline_backlog_arriving_late_is_still_delivered(self):
        self.send(ANNA)
        _, first, _ = self.call("GET", f"/live/{ROOM}/data?after=0")
        old = live.now_ms() - 40 * 60 * 1000  # recorded 40 minutes ago with no signal
        self.send(BADR, name="Badr", points=[[old, 24.0, 46.0, None, None, None]])
        _, later, _ = self.call("GET", f"/live/{ROOM}/data?after={first['cursor']}")
        badr = next(m for m in later["members"] if m["name"] == "Badr")
        self.assertEqual(old, badr["points"][0][0])

    def test_bad_updates_are_refused(self):
        now = live.now_ms()
        self.assertEqual(400, self.send(ANNA, name="")[0])
        self.assertEqual(400, self.send(ANNA, points=[[now, 95.0, 46.0, None, None, None]])[0])
        self.assertEqual(400, self.send(ANNA, points=[[now, 24.0, 46.0]])[0])
        self.assertEqual(400, self.send(ANNA, points=[[now - 3 * 24 * 3600 * 1000, 24.0, 46.0, None, None, None]])[0])
        self.assertEqual(404, self.call("POST", f"/live/short/{ANNA}", {"name": "x", "points": []})[0])

    def test_nan_infinity_and_booleans_are_refused(self):
        now = live.now_ms()
        self.assertEqual(400, self.send(ANNA, points=[[now, 24.0, 46.0, float("nan"), 0, 0]])[0])
        self.assertEqual(400, self.send(ANNA, points=[[now, 24.0, 46.0, None, float("inf"), None]])[0])
        self.assertEqual(400, self.send(ANNA, points=[[now, True, 46.0, None, None, None]])[0])

    def test_control_and_direction_characters_are_removed_from_names(self):
        self.assertEqual(200, self.send(ANNA, name="An" + chr(0x202E) + "na" + chr(10))[0])
        _, body, _ = self.call("GET", f"/live/{ROOM}/data?after=0")
        self.assertEqual("Anna", body["members"][0]["name"])
        self.assertEqual(400, self.send(BADR, name=chr(0x202E) + chr(10))[0])

    def test_bad_content_length_is_a_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.putrequest("POST", f"/live/{ROOM}/{ANNA}")
        conn.putheader("Content-Length", "abc")
        conn.endheaders()
        self.assertEqual(400, conn.getresponse().status)
        conn.close()

    def test_phones_that_stopped_sharing_free_their_seat(self):
        for i in range(live.MAX_MEMBERS):
            self.send(f"{i:022d}", ended=(i == 0))
        self.assertEqual(200, self.send("z" * 22)[0])

    def test_a_group_holds_at_most_twenty_phones(self):
        for i in range(live.MAX_MEMBERS):
            self.assertEqual(200, self.send(f"{i:022d}")[0])
        self.assertEqual(403, self.send("z" * 22)[0])
        self.assertEqual(200, self.send(f"{0:022d}")[0])  # an existing member can still send

    def test_the_same_invite_link_serves_an_iphone_and_an_android_phone(self):
        iphone = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"}
        android = {"User-Agent": "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36"}
        status, body, response = self.page(f"/live/{ROOM}", iphone)
        self.assertEqual(200, status)
        self.assertIn("text/html", response.getheader("Content-Type"))
        self.assertIn("Copy the link", body)
        self.assertNotIn("play.google.com", body)
        status, _, response = self.page(f"/live/{ROOM}", android)
        self.assertEqual(302, status)
        self.assertEqual(live.PLAY_URL, response.getheader("Location"))
        # The App Store button appears once the address is set.
        old = live.APP_STORE_URL
        live.APP_STORE_URL = "https://apps.apple.com/app/id1"
        try:
            self.assertIn("apps.apple.com/app/id1", self.page(f"/live/{ROOM}", iphone)[1])
        finally:
            live.APP_STORE_URL = old

    def opens_the_app(self, components, path):
        """As an iPhone reads the list: the first line that fits decides, and "*" also stands for "/"."""
        for line in components:
            if re.fullmatch(re.escape(line["/"]).replace(r"\*", ".*"), path):
                return not line.get("exclude", False)
        return False

    def test_iphones_are_told_which_links_open_the_app(self):
        for path, headers in (
            ("/.well-known/apple-app-site-association", {}),
            ("/apple-app-site-association", {}),
            ("/", {"X-Forwarded-Prefix": "/.well-known/apple-app-site-association"}),
        ):
            status, body, response = self.page(path, headers)
            self.assertEqual(200, status, path)
            self.assertEqual("application/json", response.getheader("Content-Type"))
            details = json.loads(body)["applinks"]["details"][0]
            self.assertEqual(["8S76Q2TMQJ.com.aljarra.app"], details["appIDs"])
            for link in (f"/live/{ROOM}", f"/live/t/{TRAIL}"):
                self.assertTrue(self.opens_the_app(details["components"], link), link)
            for link in ("/live/privacy", "/live/support", "/live/health", "/live/premium/verify", "/", "/terrain/1/2/3.png",
                         f"/live/{ROOM}/data", f"/live/{ROOM}/{ANNA}", f"/live/t/{TRAIL}/data", f"/live/t/{TRAIL}/{OWNER}"):
                self.assertFalse(self.opens_the_app(details["components"], link), link)
        # Without that header "/" stays the Android file (or nothing), as before.
        self.assertNotIn("applinks", self.page("/", {})[1])

    def test_link_without_the_app_goes_to_google_play(self):
        status, _, response = self.call("GET", f"/live/{ROOM}")
        self.assertEqual(302, status)
        self.assertEqual(live.PLAY_URL, response.getheader("Location"))

    def test_privacy_page_is_public_html_with_or_without_the_route_path(self):
        for path in ("/live/privacy", "/privacy", "/live/support", "/support"):
            status, _, response = self.call("GET", path)
            self.assertEqual(200, status)
            self.assertIn("text/html", response.getheader("Content-Type"))

    def test_app_link_file_is_served_with_or_without_the_route_path(self):
        old = live.ASSETLINKS
        live.ASSETLINKS = '[{"relation":["x"]}]'
        try:
            for path in ("/.well-known/assetlinks.json", "/"):
                status, body, _ = self.call("GET", path)
                self.assertEqual(200, status)
                self.assertEqual([{"relation": ["x"]}], body)
        finally:
            live.ASSETLINKS = old

    def test_data_is_deleted_a_day_after_the_last_update(self):
        store = live.Store(":memory:")
        now = live.now_ms()
        store.post(ROOM, ANNA, "Anna", [[now, 24.0, 46.0, None, None, None]], True, now)
        later = now + live.KEEP_MS + 11 * 60 * 1000
        self.assertEqual([], store.read(ROOM, 0, later)["members"])
        self.assertEqual(0, store.db.execute("select count(*) from points").fetchone()[0])

    def test_one_phone_keeps_only_its_newest_points(self):
        store = live.Store(":memory:")
        now = live.now_ms()
        old_cap = live.MAX_POINTS_PER_MEMBER
        live.MAX_POINTS_PER_MEMBER = 3
        try:
            for i in range(5):
                store.post(ROOM, ANNA, "Anna", [[now + i, 24.0, 46.0, None, None, None]], False, now)
        finally:
            live.MAX_POINTS_PER_MEMBER = old_cap
        times = [r[0] for r in store.db.execute("select t from points order by seq")]
        self.assertEqual([now + 2, now + 3, now + 4], times)


if __name__ == "__main__":
    unittest.main()


TRAIL = "T" * 22
OWNER = "o" * 32


class TrailTest(LiveTest):
    def trail(self, owner=OWNER, **extra):
        body = {"name": "رحلة سدير", "end": [25.61, 45.33], "km": 42.1, "data": "A" * 40}
        body.update(extra)
        return self.call("POST", f"/live/t/{TRAIL}/{owner}", body)

    def test_app_gets_the_locked_trail_and_browsers_get_only_the_end_point(self):
        self.assertEqual(200, self.trail()[0])
        status, body, _ = self.call("GET", f"/live/t/{TRAIL}/data")
        self.assertEqual((200, "A" * 40, "رحلة سدير"), (status, body["data"], body["name"]))
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", f"/t/{TRAIL}")  # Coolify may strip "/live"
        page = conn.getresponse()
        text = page.read().decode()
        conn.close()
        self.assertEqual(200, page.status)
        self.assertIn("25.610000,45.330000", text)
        self.assertIn("رحلة سدير", text)
        self.assertNotIn("A" * 40, text)

    def test_the_trail_page_tells_each_phone_how_to_open_it(self):
        self.trail()
        iphone = self.page(f"/live/t/{TRAIL}", {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"})[1]
        self.assertIn("Copy the link", iphone)
        self.assertIn("Trips → Open a trail link", iphone)
        self.assertNotIn("play.google.com", iphone)
        android = self.page(f"/live/t/{TRAIL}", {"User-Agent": "Mozilla/5.0 (Linux; Android 15; Pixel 9)"})[1]
        self.assertIn("play.google.com", android)
        self.assertNotIn("Copy the link", android)
        for page in (iphone, android):
            self.assertIn("25.610000,45.330000", page)

    def test_only_the_owner_can_replace_or_stop_a_link(self):
        self.trail()
        self.assertEqual(403, self.trail(owner="x" * 32)[0])
        self.assertEqual(404, self.call("DELETE", f"/live/t/{TRAIL}/{'x' * 32}")[0])
        self.assertEqual(200, self.call("DELETE", f"/live/t/{TRAIL}/{OWNER}")[0])
        self.assertEqual(404, self.call("GET", f"/live/t/{TRAIL}/data")[0])

    def test_bad_trails_are_refused(self):
        self.assertEqual(400, self.trail(end=[95, 45])[0])
        self.assertEqual(400, self.trail(data="not base64!")[0])
        self.assertEqual(400, self.trail(name="")[0])
        self.assertEqual(400, self.trail(km=float("nan"))[0])

    def test_names_are_escaped_on_the_page(self):
        self.trail(name="<script>x</script>")
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", f"/live/t/{TRAIL}")
        text = conn.getresponse().read().decode()
        conn.close()
        self.assertNotIn("<script>", text)

    def test_trails_are_deleted_after_90_days(self):
        self.trail()
        live.STORE.last_cleanup = 0
        live.STORE.get_trail(TRAIL, live.now_ms() + live.TRAIL_KEEP_MS + 11 * 60 * 1000)
        self.assertEqual(404, self.call("GET", f"/live/t/{TRAIL}/data")[0])


LEADER_KEY = "a" * 24
GROUP = "CfYfjZzWXmoMJYCHxIW2KTVB"  # the group that key starts; the phones' tests use the same pair
MEET = {"lat": 25.61, "lon": 45.33, "name": "محطة الوقود"}
GROUP_TRAIL = {"id": "T" * 24, "key": "k" * 43, "name": "رحلة سدير", "km": 42.1}


class PlanTest(LiveTest):
    """The meeting point and trail of a group: set by the phone that started it, seen by everyone in it."""

    rev = 0

    def plan(self, member=ANNA, room=GROUP, prefix="/live", **body):
        body.setdefault("key", LEADER_KEY)
        if "rev" not in body:  # every change has a higher number, like on the phone
            self.rev += 1
            body["rev"] = self.rev
        return self.call("POST", f"{prefix}/{room}/{member}/plan", body)[0]

    def group(self, after=0, room=GROUP):
        status, body, _ = self.call("GET", f"/live/{room}/data?after={after}")
        self.assertEqual(200, status)
        return body

    def join(self, member=ANNA, name="Anna", ended=False, points=None):
        now = live.now_ms()
        points = [[now, 24.7, 46.6, 5.0, 12.0, 90.0]] if points is None else points
        self.assertEqual(200, self.call("POST", f"/live/{GROUP}/{member}", {"name": name, "points": points, "ended": ended})[0])

    def test_group_id_is_the_hash_of_the_leader_key(self):
        self.assertEqual(GROUP, live.room_of(LEADER_KEY))
        self.assertEqual("ungWv48Bz-pBQUDeXa4iI7AD", live.room_of("abc"))

    def test_leader_sets_changes_and_removes_and_everyone_reads(self):
        self.assertIsNone(self.group()["plan"])  # present even when nothing was set: an old server has no such field
        self.assertIn("plan", self.group())
        self.assertEqual(200, self.plan(rev=0))  # an empty plan only says who leads
        leader = live.public_id(ANNA)
        self.assertEqual({"leader": leader, "rev": 0, "meet": None, "trail": None}, self.group()["plan"])
        self.assertEqual(200, self.plan(meet=MEET, trail=GROUP_TRAIL))
        self.assertEqual({"leader": leader, "rev": 1, "meet": MEET, "trail": GROUP_TRAIL}, self.group()["plan"])
        self.assertEqual(200, self.plan(meet={"lat": -10, "lon": 20}, prefix=""))  # Coolify may strip "/live"
        self.assertEqual({"lat": -10, "lon": 20, "name": ""}, self.group()["plan"]["meet"])
        self.assertIsNone(self.group()["plan"]["trail"])
        self.assertEqual(200, self.plan(meet=None))
        self.assertIsNone(self.group()["plan"]["meet"])

    def test_a_plan_held_up_on_a_weak_signal_does_not_undo_a_newer_one(self):
        now = live.now_ms()
        self.assertEqual(200, self.plan(rev=now + 5, meet=MEET))
        # The phone gave up on these two; they arrive after the change that followed them.
        self.assertEqual(200, self.plan(rev=now, meet={**MEET, "lat": 20.0}, trail=GROUP_TRAIL))
        self.assertEqual(200, self.plan(rev=0))
        self.assertEqual((now + 5, MEET, None), tuple(self.group()["plan"][k] for k in ("rev", "meet", "trail")))
        self.assertEqual(200, self.plan(rev=now + 5, meet=MEET))  # sent again because the answer was lost
        self.assertEqual(200, self.plan(rev=now + 6))
        self.assertIsNone(self.group()["plan"]["meet"])  # removed, and a late copy does not bring it back
        self.assertEqual(200, self.plan(rev=now + 5, meet=MEET))
        self.assertIsNone(self.group()["plan"]["meet"])

    def test_nobody_else_can_take_over(self):
        self.join(BADR, name="Badr")  # a friend posts before the leader has signal
        self.assertEqual(403, self.plan(member=BADR, key="b" * 24, meet=MEET))
        self.assertEqual(403, self.plan(member=BADR, key=GROUP, meet=MEET))
        self.assertEqual(403, self.plan(member=BADR, key=BADR, meet=MEET))
        for key in (None, 5, "", LEADER_KEY + "\n", "ا" * 24):
            self.assertEqual(403, self.plan(key=key, meet=MEET), key)
        self.assertIsNone(self.group()["plan"])
        self.assertEqual(200, self.plan(meet=MEET))
        self.join(ANNA, ended=True, points=[])
        self.assertEqual(403, self.plan(member=BADR, key="b" * 24, meet=None))
        self.assertEqual(403, self.plan(member=ANNA, key="b" * 24, meet=None))
        self.assertEqual(MEET, self.group()["plan"]["meet"])
        # A group started by an old app has a random id, so no key fits it: it simply has no leader.
        self.assertEqual(403, self.plan(room=ROOM, meet=MEET))

    def test_the_reply_holds_no_key_and_no_member_id(self):
        self.join()
        self.plan(meet=MEET)
        reply = json.dumps(self.group())
        self.assertNotIn(LEADER_KEY, reply)
        self.assertNotIn(ANNA, reply)
        stored = json.dumps(live.STORE.db.execute("select * from plans").fetchall())
        self.assertNotIn(LEADER_KEY, stored)
        self.assertNotIn(ANNA, stored)

    def test_bad_plans_are_refused_and_keep_the_old_one(self):
        self.plan(meet=MEET)
        bad_meets = [
            5, [], "x", {}, {"lat": 25.0}, {"lat": 91, "lon": 45}, {"lat": 25, "lon": 181}, {"lat": "25", "lon": 45},
            {"lat": True, "lon": 45}, {"lat": float("nan"), "lon": 45}, {"lat": 25, "lon": float("inf")},
            {"lat": 10 ** 400, "lon": 45}, {**MEET, "name": 5}, {**MEET, "name": None}, {**MEET, "name": "x" * 41},
        ]
        bad_trails = [
            5, {}, {**GROUP_TRAIL, "id": "short"}, {**GROUP_TRAIL, "id": "T" * 24 + "\n"}, {**GROUP_TRAIL, "id": None},
            {**GROUP_TRAIL, "key": "k" * 42}, {**GROUP_TRAIL, "key": "k" * 43 + "\n"}, {**GROUP_TRAIL, "key": 1},
            {**GROUP_TRAIL, "name": ""}, {**GROUP_TRAIL, "name": "x" * 81}, {**GROUP_TRAIL, "km": -1},
            {**GROUP_TRAIL, "km": 100000}, {**GROUP_TRAIL, "km": None}, {**GROUP_TRAIL, "km": float("nan")},
        ]
        for meet in bad_meets:
            self.assertEqual(400, self.plan(meet=meet), meet)
        for trail in bad_trails:
            self.assertEqual(400, self.plan(trail=trail), trail)
        for rev in (None, "9", 9.5, True, -1, 2 ** 53 + 1, float("nan")):
            self.assertEqual(400, self.plan(rev=rev), rev)
        self.assertEqual(MEET, self.group()["plan"]["meet"])

    def test_plan_requests_that_are_not_plans(self):
        path = f"/live/{GROUP}/{ANNA}/plan"

        def raw(data, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", self.port)
            conn.request("POST", path, body=data, headers=headers or {})
            status = conn.getresponse().status
            conn.close()
            return status

        self.assertEqual(400, raw(b"{"))
        self.assertEqual(400, raw(b"\xff\xfe"))
        self.assertEqual(400, raw(b"[" * 4000))
        self.assertEqual(403, raw(b"[]"))
        self.assertEqual(413, raw(b""))
        self.assertEqual(413, raw(json.dumps({"key": LEADER_KEY, "x": "y" * 4096}).encode()))
        self.assertEqual(404, self.call("POST", f"/live/{GROUP}/{ANNA}/other", {})[0])
        self.assertEqual(404, self.call("POST", f"/live/short/{ANNA}/plan", {})[0])

    def test_names_are_cleaned_and_forty_letters_of_any_kind_fit(self):
        self.plan(meet={**MEET, "name": " Fu" + chr(0x202E) + "el" + chr(10)})
        self.assertEqual("Fuel", self.group()["plan"]["meet"]["name"])
        self.assertEqual(200, self.plan(meet={**MEET, "name": chr(0x1F3DC) * 40}))
        self.assertEqual(chr(0x1F3DC) * 40, self.group()["plan"]["meet"]["name"])

    def test_the_plan_lives_as_long_as_the_group(self):
        store = live.STORE
        now = live.now_ms()
        store.put_plan(GROUP, ANNA, 1, {"meet": MEET, "trail": None}, now)
        store.post(GROUP, BADR, "Badr", [], False, now + live.KEEP_MS - 5)
        self.assertIsNotNone(store.read(GROUP, 0, now + live.KEEP_MS + 1000)["plan"])  # a friend is still there
        gone = now + 2 * live.KEEP_MS
        self.assertIsNone(store.read(GROUP, 0, gone)["plan"])
        self.assertEqual(0, store.db.execute("select count(*) from plans").fetchone()[0])
        # A new plan in a group with nobody in it yet is kept too.
        store.put_plan(GROUP, ANNA, 1, {"meet": MEET, "trail": None}, gone)
        self.assertIsNotNone(store.read(GROUP, 0, gone + 1000)["plan"])

    def test_a_long_group_shows_where_everyone_is_with_the_first_page(self):
        now = live.now_ms()
        rows = [[now - 5000 + i, 24.0 + i / 1000, 46.0, None, None, None] for i in range(5)]
        self.join(ANNA, points=rows)
        self.join(BADR, name="Badr", points=[[now, 25.0, 47.0, None, None, None]])
        old = live.MAX_POINTS_PER_REPLY
        live.MAX_POINTS_PER_REPLY = 3
        try:
            seen, after, pages = {"Anna": [], "Badr": []}, 0, 0
            first = {m["name"]: [p[0] for p in m["points"]] for m in self.group()["members"]}
            self.assertEqual([now - 5000, now - 4999, now - 4998, now - 4996], first["Anna"])
            self.assertEqual([now], first["Badr"])
            while pages < 9:
                page = self.group(after)
                if not any(m["points"] for m in page["members"]):
                    break
                for m in page["members"]:
                    seen[m["name"]] += [p[0] for p in m["points"]]
                after, pages = page["cursor"], pages + 1
        finally:
            live.MAX_POINTS_PER_REPLY = old
        self.assertEqual({p[0] for p in rows}, set(seen["Anna"]))  # the cursor still walks through every point
        self.assertEqual({now}, set(seen["Badr"]))
        small = {m["name"]: len(m["points"]) for m in self.group()["members"]}
        self.assertEqual({"Anna": 5, "Badr": 1}, small)

    def test_a_database_from_before_plans_opens_with_everything_in_it(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "live.sqlite")
        now = live.now_ms()
        old = sqlite3.connect(path)
        old.executescript(OLD_TABLES)
        old.execute("insert into members values(?,?,?,?,?)", (GROUP, ANNA, "Anna", 0, now))
        old.execute("insert into points(room,member,t,lat,lon,acc,spd,brg) values(?,?,?,?,?,?,?,?)", (GROUP, ANNA, now, 24.7, 46.6, 5, 1, 2))
        old.execute("insert into trails values(?,?,?,?,?,?,?,?)", (TRAIL, "o", "رحلة سدير", 25.6, 45.3, 42.1, "A" * 40, now))
        old.commit()
        old.close()
        store = live.Store(path)
        self.addCleanup(store.db.close)
        body = store.read(GROUP, 0, now)
        self.assertEqual(("Anna", [[now, 24.7, 46.6, 5, 1, 2]]), (body["members"][0]["name"], body["members"][0]["points"]))
        self.assertIsNone(body["plan"])
        self.assertEqual("رحلة سدير", store.get_trail(TRAIL, now)[0])
        store.put_plan(GROUP, ANNA, 1, {"meet": MEET, "trail": None}, now)
        self.assertEqual(MEET, store.read(GROUP, 0, now)["plan"]["meet"])


# The tables as they were before plans, for the upgrade test above.
OLD_TABLES = """
create table members(room text, member text, name text, ended integer, updated integer, primary key(room, member));
create index members_updated on members(updated);
create table points(seq integer primary key autoincrement, room text, member text, t integer, lat real, lon real, acc real, spd real, brg real);
create index points_room on points(room, seq);
create index points_member on points(room, member, seq);
create table trails(id text primary key, owner text, name text, end_lat real, end_lon real, km real, data text, created integer);
create index trails_created on trails(created);
"""


# Last, so running this file directly also runs the trail tests defined above.
if __name__ == "__main__":
    unittest.main()
