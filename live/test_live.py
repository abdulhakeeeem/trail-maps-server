"""Runs the live service on this PC and checks it.  python -m unittest test_live  (inside server/live)"""
import http.client
import json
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

    def page(self, path, headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, response.read().decode(), response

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

    def test_iphones_are_told_that_only_group_invites_open_the_app(self):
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
            self.assertEqual({"/": "/live/*"}, details["components"][-1])
            self.assertIn({"/": "/live/t/*", "exclude": True}, details["components"])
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
