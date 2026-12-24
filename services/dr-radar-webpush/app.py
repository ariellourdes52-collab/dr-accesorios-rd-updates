from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Any

import requests
import jwt
from jwt import PyJWKClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, jsonify, request
from pywebpush import WebPushException, webpush

app = Flask(__name__)

PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = Path(os.environ.get("DB_PATH", "/data/webpush.db"))
RADAR_URL = os.environ.get("RADAR_URL", "https://dr-accesorios-rd.web.app/radar.json")
SEISMIC_URL = os.environ.get("SEISMIC_URL", "https://dr-accesorios-rd.web.app/radar-seismic-v231.json")
BLOG_FEED_URL = os.environ.get(
    "BLOG_FEED_URL",
    "https://draccesoriosrd.blogspot.com/feeds/posts/default?alt=json&max-results=10",
)
POLL_SECONDS = max(15, int(os.environ.get("POLL_SECONDS", "30")))
# Web Push and both Android FCM relays share the radar cadence.
RADAR_POLL_SECONDS = max(15, min(POLL_SECONDS, int(os.environ.get("RADAR_POLL_SECONDS", "15"))))
AGENDA_URL = 'https://dr-accesorios-rd-agenda.web.app/agenda/events.json'
WEBPUSH_AGENDA_ENABLED = os.environ.get('WEBPUSH_AGENDA_ENABLED', 'false') == 'true'
# Explicit opt-in: the existing USGS path and NodoPin FCM remain unchanged.
EMSC_PRELIMINARY_ENABLED = os.environ.get('EMSC_PRELIMINARY_ENABLED', 'false').lower() == 'true'
VAPID_PUBLIC_KEY = os.environ["VAPID_PUBLIC_KEY"].strip()
VAPID_PRIVATE_KEY_B64 = os.environ["VAPID_PRIVATE_KEY"].strip()
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://draccesoriosrd.blogspot.com/").strip()
FIREBASE_PROJECT_ID = "dr-accesorios-rd"
FIREBASE_JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
GITHUB_OIDC_JWKS_URL = "https://token.actions.githubusercontent.com/.well-known/jwks"
GITHUB_OIDC_AUDIENCE = "dr-radar-webpush-social"
GITHUB_REPOSITORY = "ariellourdes52-collab/dr-accesorios-rd-updates"
ALLOWED_ORIGINS = {
    "https://dr-accesorios-rd.web.app",
    "https://dr-accesorios-rd.firebaseapp.com",
    "https://draccesoriosrd.blogspot.com",
}

_session = requests.Session()
_content_session = requests.Session()
_feed_ok = {"main": None, "seismic": None}
_emsc_health = {"lastOk": None, "attempts": 0, "error": None}
_stop = threading.Event()
_gfz = None
_publisher = None
_shadow = None
_firebase_jwks = PyJWKClient(FIREBASE_JWKS_URL)
_github_jwks = PyJWKClient(GITHUB_OIDC_JWKS_URL)


def _b64url_decode(value: str) -> bytes:
    padding = "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _write_vapid_pem() -> str:
    raw = _b64url_decode(VAPID_PRIVATE_KEY_B64)
    if len(raw) != 32:
        raise RuntimeError("VAPID_PRIVATE_KEY inválida.")
    value = int.from_bytes(raw, "big")
    key = ec.derive_private_key(value, ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = "/tmp/dr_radar_vapid_private.pem"
    Path(path).write_bytes(pem)
    return path


VAPID_PRIVATE_PEM = _write_vapid_pem()


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(db()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                endpoint TEXT PRIMARY KEY,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(subscriptions)").fetchall()}
        if "firebase_uid" not in columns:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN firebase_uid TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_uid ON subscriptions(firebase_uid)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS social_events (
                event_key TEXT PRIMARY KEY,
                received_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()


def get_meta(key: str) -> str | None:
    with closing(db()) as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def set_meta(key: str, value: str) -> None:
    with closing(db()) as conn:
        conn.execute(
            "INSERT INTO metadata(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        conn.commit()


def parse_date_ms(value: Any) -> int:
    if not value:
        return 0
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        from datetime import datetime
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except Exception:
        return 0


def first_text(obj: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = obj.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def is_current(alert: dict[str, Any]) -> bool:
    if alert.get("active") is False:
        return False
    exp = parse_date_ms(alert.get("expiresAt"))
    return not exp or exp > int(time.time() * 1000)


def alert_key(alert: dict[str, Any]) -> str:
    return first_text(alert, ["id"]) or "|".join(
        [
            first_text(alert, ["title", "name", "headline"]),
            first_text(alert, ["type", "category"]),
            first_text(alert, ["createdAt", "publishedAt", "timestamp"]),
        ]
    )


class _CycleEMSC:
    """One validated catalogue snapshot per cycle. No delivery state here."""
    def __init__(self, session):
        self.session = session
        self.response = None
        self.attempts = 0

    def get(self, url, **kwargs):
        # Only fetch_emsc uses this adapter. Replay the same raw catalogue so
        # each relay still checks freshness against its own dispatch time.
        if self.response is None:
            self.attempts += 1
            self.response = self.session.get(url, **kwargs)
        return self.response

    def load(self):
        from early_seismic import fetch_emsc
        started = time.monotonic()
        for attempt in range(3):
            try:
                events = fetch_emsc(self, int(time.time() * 1000))
                try:
                    if _shadow is not None:
                        _shadow.record("http", events)
                    if _gfz is not None:
                        _gfz.note("emsc", events)
                except Exception:
                    pass  # Timing telemetry must never retry a catalogue read.
                return self
            except Exception as exc:
                status = getattr(self.response, "status_code", None)
                transient = (status in (500, 502, 503, 504) or
                             isinstance(exc, (requests.Timeout, requests.ConnectionError)))
                if (attempt == 2 or not transient or time.monotonic() - started >= 4 or
                        "Retry-After" in getattr(self.response, "headers", {}) or
                        _stop.wait(0.75 * (attempt + 1))):
                    raise
                self.response = None


def fetch_json(url: str, allow_404: bool = False, *, session=None) -> dict[str, Any] | None:
    response = (session if session is not None else _session).get(
        url,
        params={"webpush": time.time_ns()},
        headers={"Cache-Control": "no-cache"},
        timeout=20,
    )
    if allow_404 and response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def active_alerts(pool=None, seismic_session=None) -> list[dict[str, Any]]:
    # Only network reads overlap. Preserve feed order, baseline and all writes.
    pending = None
    if pool is not None and seismic_session is not None:
        try:
            pending = pool.submit(fetch_json, SEISMIC_URL, True, session=seismic_session)
        except RuntimeError:
            pass  # Fall back to the original sequential read.
    main = None
    seismic = None
    try:
        main = fetch_json(RADAR_URL, False)
    except Exception as exc:
        print(f"[webpush] radar.json error: {exc}", flush=True)
    try:
        seismic = pending.result() if pending is not None else fetch_json(SEISMIC_URL, True)
    except Exception as exc:
        print(f"[webpush] seismic feed error: {exc}", flush=True)

    if main is None and seismic is None:
        raise RuntimeError("No se pudo consultar ningún feed.")

    rows: list[dict[str, Any]] = []
    for origin, feed in (("main", main), ("seismic", seismic)):
        if not feed:
            continue
        if isinstance(feed, dict) and isinstance(feed.get("alerts"), list):
            _feed_ok[origin] = int(time.time())
        for item in feed.get("alerts", []):
            if isinstance(item, dict) and is_current(item):
                alert = dict(item)
                alert["_origin"] = origin
                rows.append(alert)

    deduped: dict[str, dict[str, Any]] = {}
    for alert in rows:
        key = alert_key(alert)
        if key and key not in deduped:
            deduped[key] = alert
    return list(deduped.values())


def blogger_posts() -> list[dict[str, str]]:
    response = _content_session.get(
        BLOG_FEED_URL,
        params={"webpush": time.time_ns()},
        headers={"Cache-Control": "no-cache"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    feed = payload.get("feed") or {}
    entries = feed.get("entry") or []
    posts: list[dict[str, str]] = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        post_id = str((entry.get("id") or {}).get("$t") or "").strip()
        title = str((entry.get("title") or {}).get("$t") or "Nueva publicación").strip()
        published = str((entry.get("published") or {}).get("$t") or "").strip()
        url = ""
        for link in entry.get("link") or []:
            if isinstance(link, dict) and link.get("rel") == "alternate":
                url = str(link.get("href") or "").strip()
                if url:
                    break
        if post_id and url:
            posts.append(
                {
                    "id": post_id,
                    "title": title,
                    "published": published,
                    "url": url,
                }
            )
    return posts


def verify_firebase_id_token(token: str) -> str:
    signing_key = _firebase_jwks.get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        audience=FIREBASE_PROJECT_ID,
        issuer=f"https://securetoken.google.com/{FIREBASE_PROJECT_ID}",
        options={"require": ["exp", "iat", "sub", "aud", "iss"]},
    )
    uid = str(claims.get("sub") or "").strip()
    if not uid or len(uid) > 128:
        raise ValueError("Firebase UID inválido.")
    return uid


def verify_github_oidc(token: str) -> dict[str, Any]:
    signing_key = _github_jwks.get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        audience=GITHUB_OIDC_AUDIENCE,
        issuer="https://token.actions.githubusercontent.com",
        options={"require": ["exp", "iat", "sub", "aud", "iss"]},
    )
    if claims.get("repository") != GITHUB_REPOSITORY:
        raise ValueError("Repositorio OIDC no autorizado.")
    if claims.get("ref") != "refs/heads/main":
        raise ValueError("Ref OIDC no autorizado.")
    return claims


def list_subscriptions(firebase_uid: str | None = None) -> list[dict[str, str]]:
    with closing(db()) as conn:
        if firebase_uid:
            rows = conn.execute(
                "SELECT endpoint,p256dh,auth FROM subscriptions WHERE firebase_uid=?",
                (firebase_uid,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT endpoint,p256dh,auth FROM subscriptions").fetchall()
        return [dict(row) for row in rows]


def delete_subscription(endpoint: str) -> None:
    with closing(db()) as conn:
        conn.execute("DELETE FROM subscriptions WHERE endpoint=?", (endpoint,))
        conn.commit()


def push_payload(alert: dict[str, Any]) -> dict[str, Any]:
    title = first_text(alert, ["title", "name", "headline"]) or "Nueva alerta en DR Radar"
    description = first_text(alert, ["description", "message", "body", "summary"]) or "Hay una nueva alerta activa en DR Radar."
    link = first_text(alert, ["url", "link"]) or "https://draccesoriosrd.blogspot.com/"
    category = first_text(alert, ["type", "category"]) or ("sismo" if alert.get("_origin") == "seismic" else "radar")
    if alert.get("_origin") == "seismic" and (alert.get("earthquake") or {}).get("source") == "USGS":
        title = "CONFIRMACIÓN USGS · " + title
    return {
        "title": f"DR Radar · {title}",
        "body": description[:220],
        "url": link,
        "tag": ("dr-radar-" + alert_key(alert))[:180],
        "category": category,
    }


def send_payload(payload_data: dict[str, Any], firebase_uid: str | None = None) -> tuple[int, int]:
    sent = 0
    removed = 0
    payload = json.dumps(payload_data, ensure_ascii=False)
    for sub in list_subscriptions(firebase_uid):
        info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
        }
        try:
            webpush(
                subscription_info=info,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_PEM,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=3600,
            )
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                delete_subscription(sub["endpoint"])
                removed += 1
            else:
                print(f"[webpush] push error status={status}: {exc}", flush=True)
        except Exception as exc:
            print(f"[webpush] push error: {exc}", flush=True)
    return sent, removed


def send_alert(alert: dict[str, Any]) -> tuple[int, int]:
    return send_payload(push_payload(alert))


def post_payload(post: dict[str, str]) -> dict[str, str]:
    post_id = post["id"]
    return {
        "title": "DR Accesorios RD · Nuevo artículo",
        "body": post["title"][:220],
        "url": post["url"],
        "tag": ("dr-post-" + post_id)[-180:],
        "category": "post",
    }


def social_payload(event: dict[str, Any]) -> dict[str, str]:
    event_type = str(event.get("type") or "").upper()
    actor = str(event.get("actorName") or event.get("actorUserName") or "Alguien").strip()
    article_title = str(event.get("articleTitle") or "").strip()
    article_url = str(event.get("articleUrl") or "https://draccesoriosrd.blogspot.com/").strip()

    if "REPLY" in event_type:
        title = "💬 Te respondieron"
        body = f"{actor} respondió a tu comentario"
    elif "LIKE" in event_type:
        title = "❤️ Nueva reacción"
        body = f"{actor} indicó que le gusta tu comentario"
    elif "COMMENT" in event_type:
        title = "💬 Nueva conversación"
        body = f"{actor} comentó en una conversación que sigues"
    else:
        title = "🔔 Nueva actividad social"
        body = str(event.get("body") or "Tienes nueva actividad en DR Accesorios RD").strip()

    if article_title:
        body = f"{body} · {article_title}"

    event_key = str(event.get("eventKey") or event.get("eventId") or "")
    return {
        "title": title,
        "body": body[:220],
        "url": article_url,
        "tag": ("dr-social-" + event_key)[-180:],
        "category": "social",
    }


def social_event_seen(event_key: str) -> bool:
    with closing(db()) as conn:
        row = conn.execute("SELECT 1 FROM social_events WHERE event_key=?", (event_key,)).fetchone()
        return row is not None


def mark_social_event(event_key: str) -> None:
    with closing(db()) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO social_events(event_key,received_at) VALUES(?,?)",
            (event_key, int(time.time())),
        )
        conn.commit()


def agenda_feed() -> list[dict[str, Any]]:
    result = _content_session.get(AGENDA_URL, timeout=12, allow_redirects=False,
                          headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    result.raise_for_status()
    if len(result.content) > 600_000:
        raise ValueError("Agenda feed too large")
    data = result.json()
    if data.get("schemaVersion") != 1 or not isinstance(data.get("revision"), int):
        raise ValueError("Agenda schema incompatible")
    items = data.get("events")
    if not isinstance(items, list) or len(items) > 250:
        raise ValueError("Agenda events invalid")
    return [e for e in items if isinstance(e, dict) and
            isinstance(e.get("id"), str) and
            e["id"].startswith("evt-") and len(e["id"]) <= 96]


def agenda_push_allowed(event: dict[str, Any]) -> bool:
    # Fail closed. Publishing a catalog item does NOT imply consent to broadcast.
    # Legacy entries, Telegram-only and FCM-only entries never trigger iOS Web Push.
    return event.get("notifyWebPush") is True and event.get("status") == "confirmed"


def agenda_push_payload(event: dict[str, Any]) -> dict[str, str]:
    eid = event["id"]
    return {
        "title": "📅 DR Agenda · Nuevo evento",
        "body": str(event.get("title") or "Evento disponible")[:200],
        "url": "https://dr-accesorios-rd.web.app/radar-alertas/agenda.html?evento=" + eid,
        "tag": ("dr-agenda-" + eid)[:180],
        "category": "agenda",
    }


def _web_cycle(alerts, official, catalogue):
    # Preserve feed-before-preliminary order within the Web Push ledger.
    if alerts is not None:
        try:
            current_keys = [alert_key(a) for a in alerts if alert_key(a)]
            raw_seen = get_meta("seen_alert_keys")
            from web_seismic_dedup import dispatch_feed
            if raw_seen is None:
                dispatch_feed(alerts, set(), alert_key, send_alert, get_meta, set_meta,
                              int(time.time() * 1000), baseline=True)
                set_meta("seen_alert_keys", json.dumps(current_keys))
                print(f"[webpush] radar baseline initialized with {len(current_keys)} active alerts", flush=True)
            else:
                try:
                    seen = set(json.loads(raw_seen))
                except Exception:
                    seen = set()
                dispatch_feed(alerts, seen, alert_key, send_alert, get_meta, set_meta,
                              int(time.time() * 1000))
                merged = list(dict.fromkeys(current_keys + list(seen)))[:500]
                if raw_seen != json.dumps(merged):
                    set_meta("seen_alert_keys", json.dumps(merged))
            set_meta("last_radar_poll_ok", str(int(time.time())))
        except Exception as exc:
            print("[webpush] radar dispatch error: " + type(exc).__name__, flush=True)
    emsc_read = catalogue()
    if emsc_read is not None and EMSC_PRELIMINARY_ENABLED:
        try:
            from early_seismic import poll_preliminary
            # Preserve the official feed check before any preliminary dispatch.
            # The EMSC-RTS earthquake catalogue itself remains required.
            from web_seismic_dedup import skip_direct
            now_ms = int(time.time() * 1000)
            poll_preliminary(emsc_read, now_ms, official,
                             get_meta, set_meta, send_payload,
                             skip_event=lambda event: skip_direct(event, get_meta, now_ms))
        except Exception as preliminary_error:
            print("[webpush] EMSC preliminary poll error: " +
                  type(preliminary_error).__name__, flush=True)


    # Serialized with both existing Web Push paths and their persistent history.
    if globals().get("_gfz") is not None and EMSC_PRELIMINARY_ENABLED:
        try:
            _gfz.deliver(get_meta, set_meta, send_payload)
        except Exception as exc:
            print("[geofon] web only " + type(exc).__name__, flush=True)


def _nodopin_cycle(alerts, official, catalogue):
    if alerts is not None and os.environ.get("NODOPIN_RAILWAY_FCM_ENABLED", "").lower() == "true":
        try:
            from nodopin_fcm_bridge import relay_once
            relay_once(alerts, get_meta, set_meta)
        except Exception as nodopin_error:
            print(
                "[nodopin-railway-fcm] optional relay failed: "
                + type(nodopin_error).__name__,
                flush=True,
            )
    emsc_read = catalogue()
    if emsc_read is not None and os.environ.get("NODOPIN_EMSC_PRELIMINARY_FCM_ENABLED", "").lower() == "true":
        try:
            from early_seismic import fetch_emsc
            from early_fcm import relay_preliminary
            now_ms = int(time.time() * 1000)
            emsc_events = fetch_emsc(emsc_read, now_ms)
            relay_preliminary(emsc_events, official, get_meta, set_meta, now_ms=now_ms)
        except Exception as android_error:
            print("[nodopin-emsc-fcm] optional relay error: " +
                  type(android_error).__name__, flush=True)


def monitor_loop() -> None:
    with requests.Session() as seismic_session, requests.Session() as emsc_session, ThreadPoolExecutor(
        max_workers=3, thread_name_prefix="radar-feed"
    ) as pool:
        _monitor_cycles(pool, seismic_session, emsc_session, _shadow)


def _monitor_cycles(pool, seismic_session, emsc_session, wake=None) -> None:
    print(f"[webpush] radar + FCM every {RADAR_POLL_SECONDS}s, blog/agenda {POLL_SECONDS}s", flush=True)
    global _emsc_health
    from threading import Lock
    from concurrent.futures import Future

    def submit_once(fn, *args):
        # A failed thread start can leave a task queued. Both the queued
        # task and inline fallback share one claim and one outcome.
        claim = Lock()
        outcome = Future()

        def run():
            if not claim.acquire(blocking=False):
                return
            try:
                outcome.set_result(fn(*args))
            except Exception as exc:
                outcome.set_exception(exc)

        try:
            pool.submit(run)
        except RuntimeError:
            run()
        return outcome

    direct = (EMSC_PRELIMINARY_ENABLED or
              os.environ.get("NODOPIN_EMSC_PRELIMINARY_FCM_ENABLED", "").lower() == "true" or
              os.environ.get("DR_ANDROID_EMSC_FCM_MODE", "off").strip().lower() == "live")
    while not _stop.is_set():
        snapshot = _CycleEMSC(emsc_session)
        pending = submit_once(snapshot.load) if direct else None

        try:
            alerts = active_alerts(pool, seismic_session)
        except Exception as exc:
            print("[webpush] radar monitor error: " + type(exc).__name__, flush=True)
            alerts = None
        official = [a for a in (alerts or []) if a.get("_origin") == "seismic"]

        if globals().get("_gfz") is not None:
            try:
                _gfz.note("usgs", [dict(q, id=a.get("id", "")) for a in official
                                   if isinstance(q := a.get("earthquake"), dict) and q.get("source") == "USGS"])
            except Exception:
                pass

        def catalogue():
            if pending is None:
                return None
            try:
                return pending.result()
            except Exception:
                return None  # The monitor reports this error once below.

        # Reuse the read pool. Each channel owns its ordered dispatch.
        jobs = [submit_once(channel, alerts, official, catalogue)
                for channel in (_nodopin_cycle, _web_cycle)]

        emsc_read = None
        if direct:
            try:
                emsc_read = pending.result()
                _emsc_health = dict(lastOk=int(time.time()), attempts=snapshot.attempts, error=None)
            except Exception as exc:
                code = getattr(snapshot.response, "status_code", None)
                error = str(code) if code and code >= 400 else type(exc).__name__
                _emsc_health = dict(lastOk=_emsc_health["lastOk"], attempts=snapshot.attempts, error=error)
                print(f"[radar] EMSC read failed {error} attempts={snapshot.attempts}", flush=True)

        dr_mode = os.environ.get("DR_ANDROID_EMSC_FCM_MODE", "off").strip().lower()
        if dr_mode == "validate" or (dr_mode != "off" and emsc_read is not None):
            try:
                from dr_android_early_fcm import relay_once as relay_dr_android_preliminary
                relay_dr_android_preliminary(emsc_read, get_meta, set_meta, official)
            except Exception as dr_android_error:
                print("[dr-android-emsc] isolated relay error: " +
                      type(dr_android_error).__name__ + ": " + str(dr_android_error)[:160], flush=True)

        # Never replay a submitted send, even if a worker raises.
        for job in jobs:
            try:
                job.result()
            except Exception as exc:
                print("[radar] dispatch worker error: " + type(exc).__name__, flush=True)

        if wake is not None and wake.accelerate:
            try:
                wake.wait_for_poll(RADAR_POLL_SECONDS)
                continue
            except Exception as exc:
                print("[emsc-wake] fallback " + type(exc).__name__, flush=True)
                wake = None
        _stop.wait(RADAR_POLL_SECONDS)


def content_loop() -> None:
    # Independent HTTP session and separate ledgers. One worker per feed.
    while not _stop.is_set():
        try:
            posts = blogger_posts()
            current_post_ids = [post["id"] for post in posts]
            raw_seen_posts = get_meta("seen_post_ids")
            if raw_seen_posts is None:
                set_meta("seen_post_ids", json.dumps(current_post_ids))
                print(f"[webpush] blog baseline initialized with {len(current_post_ids)} posts", flush=True)
            else:
                try:
                    seen_posts = set(json.loads(raw_seen_posts))
                except Exception:
                    seen_posts = set()

                fresh_posts = [post for post in reversed(posts) if post["id"] not in seen_posts]
                for post in fresh_posts:
                    sent, removed = send_payload(post_payload(post))
                    print(
                        f"[webpush] new post id={post['id']!r} sent={sent} removed={removed} title={post['title']!r}",
                        flush=True,
                    )

                merged_posts = list(dict.fromkeys(current_post_ids + list(seen_posts)))[:500]
                encoded_posts = json.dumps(merged_posts)
                if raw_seen_posts != encoded_posts:
                    set_meta("seen_post_ids", encoded_posts)
            set_meta("last_blog_poll_ok", str(int(time.time())))
        except Exception as exc:
            print(f"[webpush] blog monitor error: {exc}", flush=True)

        # Agenda isolation: first poll records a baseline and never sends historical events.
        # A fresh ID is recorded before delivery to avoid ambiguous duplicate sends.
        try:
            agenda = agenda_feed()
            # Same Railway polling trigger; separate optional NodoPin Agenda FCM.
            # DR Agenda original Web Push publication and its ledger stay intact.
            if os.environ.get("NODOPIN_RAILWAY_FCM_AGENDA_ENABLED", "").lower() == "true":
                try:
                    from nodopin_fcm_bridge import relay_agenda_once
                    relay_agenda_once(agenda, get_meta, set_meta)
                except Exception as nodopin_agenda_error:
                    print("[nodopin-agenda-fcm] optional relay failed: " +
                          type(nodopin_agenda_error).__name__, flush=True)
            ids = [e["id"] for e in agenda]
            previous = get_meta("seen_agenda_event_ids_v1")
            if previous is None:
                set_meta("seen_agenda_event_ids_v1", json.dumps(ids[:250]))
                print(f"[agenda webpush] baseline={len(ids)}", flush=True)
            else:
                known = set(json.loads(previous))
                new_items = [e for e in agenda if e["id"] not in known]
                encoded_ids = json.dumps(list(dict.fromkeys(ids + list(known)))[:500])
                if previous != encoded_ids:
                    set_meta("seen_agenda_event_ids_v1", encoded_ids)
                if WEBPUSH_AGENDA_ENABLED:
                    now = datetime.now(timezone.utc)
                    for item in new_items:
                        if not agenda_push_allowed(item):
                            continue
                        try:
                            until = datetime.fromisoformat(str(item.get("endAt") or item.get("startAt")).replace("Z","+00:00"))
                            if until.tzinfo is None or until.astimezone(timezone.utc) <= now:
                                continue
                        except (ValueError, TypeError):
                            continue
                        sent, removed = send_payload(agenda_push_payload(item))
                        print(f"[agenda webpush] id={item['id']!r} sent={sent} removed={removed}", flush=True)
            set_meta("last_agenda_poll_ok", str(int(time.time())))
        except Exception as exc:
            print(f"[agenda webpush] poll error: {type(exc).__name__}", flush=True)



        _stop.wait(POLL_SECONDS)


@app.after_request
def cors_headers(response):
    origin = request.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,DELETE,OPTIONS"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/radar/gfz-reviewed", methods=["GET"])
def gfz_reviewed():
    events = _gfz.reviewed_snapshot() if _gfz and os.getenv("GFZ_FEED","1") == "1" else []
    response = jsonify(schema=1, generatedAt=int(time.time()*1000), events=events)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/radar/claim", methods=["POST"])
def publisher_claim():
    if _publisher is None or request.content_length != 64 or request.mimetype != "text/plain":
        return "denied", 403
    action = _publisher.claim(request.stream.read(64))
    return action, 403 if action == "denied" else 200


@app.route("/health", methods=["GET"])
def health():
    with closing(db()) as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM subscriptions").fetchone()["n"]
        linked = conn.execute(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE firebase_uid IS NOT NULL AND firebase_uid != ''"
        ).fetchone()["n"]
    radar = get_meta("last_radar_poll_ok")
    blog = get_meta("last_blog_poll_ok")
    return jsonify(
        ok=True,
        subscriptions=count,
        socialLinkedSubscriptions=linked,
        lastPollOk=max(filter(None, (radar, blog)), default=None),
        lastRadarPollOk=radar,
        lastBlogPollOk=blog,
        lastSocialDispatchAt=get_meta("last_social_dispatch_at"),
        agendaWebPushEnabled=WEBPUSH_AGENDA_ENABLED,
        emscPreliminaryEnabled=EMSC_PRELIMINARY_ENABLED,
        nodopinEmscPreliminaryFcmEnabled=os.environ.get('NODOPIN_EMSC_PRELIMINARY_FCM_ENABLED', '').lower() == 'true',
        drAndroidEmscFcmMode=os.environ.get('DR_ANDROID_EMSC_FCM_MODE', 'off'),
        lastAgendaPollOk=get_meta("last_agenda_poll_ok"),
        emscRead=_emsc_health,
        publisherWake=dict(_publisher.state) if _publisher else None,
        geofon=_gfz.health() if _gfz is not None else None,
        emscShadow=_shadow.health() if _shadow is not None else None,
        feedReadOk=_feed_ok.copy(),
        pollSeconds=RADAR_POLL_SECONDS,
        contentPollSeconds=POLL_SECONDS,
        nodopinFcmEnabled=os.environ.get("NODOPIN_RAILWAY_FCM_ENABLED", "").lower() == "true",
        blogFeed=BLOG_FEED_URL,
    )


@app.route("/vapid-public-key", methods=["GET"])
def vapid_public_key():
    return jsonify(publicKey=VAPID_PUBLIC_KEY)


@app.route("/subscribe", methods=["OPTIONS"])
@app.route("/unsubscribe", methods=["OPTIONS"])
def preflight():
    return ("", 204)


@app.route("/subscribe", methods=["POST"])
def subscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    keys = data.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    id_token = str(data.get("idToken") or "").strip()
    firebase_uid = None
    if id_token:
        try:
            firebase_uid = verify_firebase_id_token(id_token)
        except Exception as exc:
            print(f"[webpush] invalid Firebase token: {exc}", flush=True)
            return jsonify(ok=False, error="Token de Firebase inválido."), 401

    if not endpoint.startswith("https://") or not p256dh or not auth:
        return jsonify(ok=False, error="Suscripción inválida."), 400
    if len(endpoint) > 4096 or len(p256dh) > 1024 or len(auth) > 1024:
        return jsonify(ok=False, error="Suscripción fuera de límites."), 400

    now = int(time.time())
    with closing(db()) as conn:
        conn.execute(
            """
            INSERT INTO subscriptions(endpoint,p256dh,auth,created_at,last_seen_at,firebase_uid)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(endpoint) DO UPDATE SET
              p256dh=excluded.p256dh,
              auth=excluded.auth,
              last_seen_at=excluded.last_seen_at,
              firebase_uid=COALESCE(excluded.firebase_uid, subscriptions.firebase_uid)
            """,
            (endpoint, p256dh, auth, now, now, firebase_uid),
        )
        conn.commit()

    return jsonify(ok=True)


@app.route("/social-uids", methods=["GET"])
def social_uids():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify(ok=False, error="No autorizado."), 401
    token = auth_header.split(" ", 1)[1].strip()
    try:
        verify_github_oidc(token)
    except Exception as exc:
        print(f"[webpush] invalid GitHub OIDC for social-uids: {exc}", flush=True)
        return jsonify(ok=False, error="OIDC inválido."), 401

    with closing(db()) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT firebase_uid
            FROM subscriptions
            WHERE firebase_uid IS NOT NULL AND firebase_uid != ''
            ORDER BY firebase_uid
            """
        ).fetchall()
    return jsonify(ok=True, uids=[row["firebase_uid"] for row in rows])


@app.route("/dispatch-social", methods=["POST"])
def dispatch_social():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify(ok=False, error="No autorizado."), 401
    token = auth_header.split(" ", 1)[1].strip()
    try:
        verify_github_oidc(token)
    except Exception as exc:
        print(f"[webpush] invalid GitHub OIDC: {exc}", flush=True)
        return jsonify(ok=False, error="OIDC inválido."), 401

    payload = request.get_json(silent=True) or {}
    events = payload.get("events") or []
    if not isinstance(events, list) or len(events) > 300:
        return jsonify(ok=False, error="Lote social inválido."), 400

    baseline = get_meta("social_baseline_initialized") != "1"
    sent_total = 0
    removed_total = 0
    processed = 0

    for event in events:
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type") or "").upper()
        if "UNLIKE" in event_type:
            continue
        recipient_uid = str(event.get("recipientUid") or "").strip()
        event_key = str(event.get("eventKey") or event.get("eventId") or "").strip()
        if not recipient_uid or not event_key or social_event_seen(event_key):
            continue

        if not baseline:
            sent, removed = send_payload(social_payload(event), recipient_uid)
            sent_total += sent
            removed_total += removed
        mark_social_event(event_key)
        processed += 1

    if baseline:
        set_meta("social_baseline_initialized", "1")
    set_meta("last_social_dispatch_at", str(int(time.time())))
    return jsonify(
        ok=True,
        baseline=baseline,
        processed=processed,
        sent=sent_total,
        removed=removed_total,
    )


@app.route("/unsubscribe", methods=["POST", "DELETE"])
def unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    if endpoint:
        delete_subscription(endpoint)
    return jsonify(ok=True)


init_db()

if os.environ.get("DISABLE_MONITOR", "0") != "1":
    if EMSC_PRELIMINARY_ENABLED and os.environ.get("EMSC_WS_SHADOW", "1") == "1":
        try:
            from emsc_shadow import Shadow
            _shadow = Shadow(accelerate=os.environ.get("EMSC_WS_WAKE", "1") == "1")
            threading.Thread(target=_shadow.run, args=(_stop,), name="emsc-observe", daemon=True).start()
        except Exception as exc:
            _shadow = None
            print("[emsc-observe] unavailable " + type(exc).__name__, flush=True)
    threading.Thread(target=monitor_loop, name="dr-radar-webpush-monitor", daemon=True).start()
    threading.Thread(target=content_loop, name="dr-content-monitor", daemon=True).start()

    if _shadow is not None and _shadow.accelerate and os.environ.get("GEOFON_WAKE", "1") == "1":
        try:
            from geofon import Observer
            _gfz = Observer(_shadow.signal.set)
            threading.Thread(target=_gfz.run, args=(_stop,), name="geofon-observe", daemon=True).start()
        except Exception as exc:
            _gfz = None
            print("[geofon] unavailable " + type(exc).__name__, flush=True)

    if os.getenv("RADAR_WAKE_URL"):
        try:
            from publisher_wake import Publisher
            _publisher = Publisher(os.environ["RADAR_WAKE_URL"],
                                   lambda: _gfz.reviewed_snapshot() if _gfz and os.getenv("GFZ_FEED","1") == "1" else [])
            threading.Thread(target=_publisher.run, args=(_stop,), name="publisher-wake", daemon=True).start()
        except Exception as exc:
            _publisher = None
            print("[publisher] disabled " + type(exc).__name__, flush=True)
