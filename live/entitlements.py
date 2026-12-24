"""Verify Aljarra Premium credentials without storing purchase or invite tokens."""
import base64
import hashlib
import json
import sqlite3
from contextlib import closing
import os
import re
from datetime import datetime

PACKAGE = "com.aljarra.app"
PRODUCT = "aljarra_premium"
PLAN = "annual"
# 8 letters and digits, easy to type; the first invites were 43 characters and still work.
INVITE = re.compile(r"[A-Z0-9]{8}|[A-Za-z0-9_-]{43}")
VALID_STATES = {
    "SUBSCRIPTION_STATE_ACTIVE",
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
    "SUBSCRIPTION_STATE_CANCELED",
}


def subscription_expiry(purchase, now):
    if purchase.get("subscriptionState") not in VALID_STATES:
        return 0
    valid_until = 0
    for item in purchase.get("lineItems", []):
        if item.get("productId") != PRODUCT or item.get("offerDetails", {}).get("basePlanId") != PLAN:
            continue
        try:
            expires = int(datetime.fromisoformat(item["expiryTime"].replace("Z", "+00:00")).timestamp() * 1000)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if expires > now:
            valid_until = max(valid_until, expires)
    return valid_until


def verify_play(token, now):
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    from urllib.parse import quote

    scopes = ["https://www.googleapis.com/auth/androidpublisher"]
    encoded_credentials = os.environ.get("PLAY_SERVICE_ACCOUNT_B64")
    if encoded_credentials:
        from google.oauth2.service_account import Credentials

        account = json.loads(base64.b64decode(encoded_credentials, validate=True))
        credentials = Credentials.from_service_account_info(account, scopes=scopes)
    else:
        credentials, _ = google.auth.default(scopes=scopes)
    root = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/" + PACKAGE
    encoded = quote(token, safe="")
    with AuthorizedSession(credentials) as session:
        response = session.get(root + "/purchases/subscriptionsv2/tokens/" + encoded, timeout=8)
        if response.status_code in (404, 410):
            return 0
        response.raise_for_status()
        purchase = response.json()
        expires = subscription_expiry(purchase, now)
        if expires and purchase.get("acknowledgementState") == "ACKNOWLEDGEMENT_STATE_PENDING":
            ack = session.post(
                root + "/purchases/subscriptions/" + PRODUCT + "/tokens/" + encoded + ":acknowledge",
                json={},
                timeout=8,
            )
            ack.raise_for_status()
        return expires


def entitlement(body, now):
    if not isinstance(body, dict):
        return 400, {"error": "invalid credential"}
    invite = body.get("invite")
    token = body.get("purchaseToken")
    if isinstance(invite, str) and INVITE.fullmatch(invite) and token is None:
        allowed = set(os.environ.get("PREMIUM_INVITE_HASHES", "").split())
        digest = hashlib.sha256(invite.encode()).hexdigest()
        installation = body.get("installation")
        if digest not in allowed or not isinstance(installation, str) or not re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", installation
        ):
            return 403, {"error": "invalid invite"}
        binding = hashlib.sha256(installation.encode()).hexdigest()
        with closing(sqlite3.connect(os.environ.get("LIVE_DB", "/livedata/live.sqlite"))) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS invite_claims (digest TEXT PRIMARY KEY, binding TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO invite_claims VALUES (?, ?)", (digest, binding))
            owner = db.execute("SELECT binding FROM invite_claims WHERE digest = ?", (digest,)).fetchone()
            if owner[0] != binding:
                return 403, {"error": "invite already used"}
        return 200, {
            "premiumUntil": now + 30 * 86_400_000,
            "complimentary": True,
            "mapTiles": os.environ.get("FRIEND_HIGHRES_TILES_URL", ""),
        }
    if isinstance(token, str) and 16 <= len(token) <= 2048 and invite is None:
        try:
            expires = verify_play(token, now)
        except Exception:
            # External API errors may contain the credential in their URL.
            return 503, {"error": "purchase verification unavailable"}
        return 200, {"premiumUntil": expires, "complimentary": False}
    return 400, {"error": "invalid credential"}
