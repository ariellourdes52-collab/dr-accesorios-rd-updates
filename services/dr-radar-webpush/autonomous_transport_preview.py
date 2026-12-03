"""R45 autonomous transport contract, validation only.

This module is not imported by app.py. No real notifications can be sent.
Do not identify experimental DR Radar detections as EMSC or USGS.
"""
from __future__ import annotations

import re
import time
import math

SOURCE = "DR-RADAR-AUTONOMO"
EVENT_ID = re.compile(r"dr-auto-[0-9a-f]{24}")
NODOPIN_PROJECT = "nexlink-3d017"
DR_PROJECT = "dr-accesorios-rd"


def preview(event, now_ms):
    if (event.get("schema") != "dr-radar-autonomous-candidate-v1"
            or event.get("source") != SOURCE
            or event.get("mode") != "shadow"
            or event.get("publicAlertAuthorized") is not False):
        raise ValueError("Expected experimental shadow event")
    eid = event.get("id")
    if not isinstance(eid, str) or not EVENT_ID.fullmatch(eid):
        raise ValueError("Invalid autonomous event ID")
    mag, lat, lon = (event[k] for k in ("magnitudeEstimate", "latitude", "longitude"))
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in (mag, lat, lon)):
        raise ValueError("Invalid estimates")
    calibration = event.get("magnitudeCalibration")
    if (not isinstance(calibration, dict)
            or calibration.get("version") != "R44-station-distance-shadow-v1"
            or calibration.get("publicAlertAuthorized") is not False):
        raise ValueError("Corrected R44 calibration required")
    raw, corrected, gate = (calibration.get(k) for k in
                            ("original", "corrected", "gateEstimate"))
    if any(type(v) not in (int, float) or not math.isfinite(v)
           for v in (raw, corrected, gate)):
        raise ValueError("Invalid calibrated magnitude")
    if gate != min(raw, corrected) or mag != gate:
        raise ValueError("Uncorrected or inconsistent magnitude blocked")
    t, decision = event["eventTimeMs"], event["decisionTimeMs"]
    if (type(t) is not int or type(decision) is not int or not
            (0 < t <= decision <= now_ms and now_ms - t <= 180000)):
        raise ValueError("Stale or invalid event")
    if not (4 <= mag <= 10 and 15 <= lat <= 22 and -73.5 <= lon <= -63):
        raise ValueError("Outside experimental preview limits")
    for key, minimum in (("pStations", 8), ("amplitudeStations", 3)):
        if type(event.get(key)) is not int or event[key] < minimum:
            raise ValueError("Insufficient station evidence")
    title = f"DR Radar · PRUEBA INTERNA · M{mag:.1f}"
    body = "Estimación experimental de DR Radar. Sin confirmar. NO es una alerta pública."
    data = {"title": title, "body": body, "kind": "dr_radar_autonomous_preview_v1",
            "source": SOURCE, "category": "seismic_preliminary",
            "id": eid, "eventTimeMs": str(t)}
    return {
        "nodopin_android": {"validate_only": True, "message": {
            "topic": "nodopin_dr_seismic_v1", "data": dict(data),
            "android": {"priority": "high", "ttl": "60s",
                        "restricted_package_name": "org.nodaviva.mesh"}}},
        "dr_android": {"validate_only": True, "message": {
            "topic": "radar_seismic_v231", "data": dict(data),
            "notification": {"title": title, "body": body},
            "android": {"priority": "high", "ttl": "60s"}}},
        "dr_web_preview": {"title": title, "body": body, "tag": eid,
                           "category": "earthquake",
                           "url": "https://dr-accesorios-rd.web.app/"},
        "publicAlertAuthorized": False,
    }


def validate_android_transport(event):
    """Explicit manual invocation only; FCM validates, never delivers."""
    import requests
    from nodopin_fcm_bridge import _get_access_token as nodopin_token
    from dr_android_early_fcm import _get_access_token as dr_token
    payloads = preview(event, int(time.time() * 1000))
    result = {}
    for key, project, get_token in (
        ("nodopin_android", NODOPIN_PROJECT, nodopin_token),
        ("dr_android", DR_PROJECT, dr_token),
    ):
        payload = payloads[key]
        if payload.get("validate_only") is not True:
            raise RuntimeError("Non-validation request blocked")
        response = requests.post(
            f"https://fcm.googleapis.com/v1/projects/{project}/messages:send",
            json=payload, headers={"Authorization": "Bearer " + get_token()},
            timeout=15, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"{key} validation HTTP {response.status_code}")
        result[key] = "validated_only"
    return {"validation": result, "notificationsSent": 0}
