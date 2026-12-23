"""Only reviewed GFZ earthquakes can initiate Web Push. No Android sender."""
import re
from xml.etree import ElementTree as ET
from early_seismic import _timestamp, _distance, CENTER, RULES
from web_seismic_dedup import read_history, direct_history, remember, exact, probable

ID = re.compile(r"gfz[0-9]{4}[a-z]{4,8}")
AGE = 15 * 60 * 1000


def reviewed(data, record):
    """Cross-check the preferred QuakeML solution against the regional text feed."""
    uid = record["id"]
    if not ID.fullmatch(uid) or len(data)>262144 or b"<!" in data or b"\0" in data:
        return None
    root = ET.fromstring(data)
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    events = root.findall(".//event")
    if len(events)!=1 or events[0].get("publicID","").split("/")[-1] != uid:
        return None
    event = events[0]
    # GFZ can omit the event type on reviewed solutions (gfz2025uoyy).
    kind = event.findtext("type")
    if kind not in (None, "earthquake"):
        return None
    place = next((d.findtext("text","") for d in event.findall("description")
                  if "dominican republic" in d.findtext("text","").casefold()), None)
    if not place:
        return None
    def preferred(tag, key):
        ref = event.findtext(key)
        found = [x for x in event.findall(tag) if ref and x.get("publicID")==ref]
        return found[0] if len(found)==1 else None
    origin = preferred("origin","preferredOriginID")
    mag = preferred("magnitude","preferredMagnitudeID")
    if origin is None or mag is None or mag.findtext("originID")!=origin.get("publicID"):
        return None
    if origin.findtext("evaluationMode")!="manual" or origin.findtext("evaluationStatus") in ("rejected","preliminary"):
        return None
    if kind is None and (origin.findtext("evaluationStatus") not in ("confirmed","reviewed","final")
                         or event.findtext("creationInfo/agencyID") != "GFZ"
                         or mag.findtext("creationInfo/agencyID") != "GFZ"):
        return None
    if origin.findtext("creationInfo/agencyID")!="GFZ":
        return None
    t = _timestamp(origin.findtext("time/value"))
    lat, lon, m = (float(x) for x in (origin.findtext("latitude/value"),
                                     origin.findtext("longitude/value"),mag.findtext("mag/value")))
    if not (17<=lat<=21 and -73<=lon<=-67 and 4<=m<10 and t>0
            and abs(t-record["eventTime"])<2000 and abs(m-record["magnitude"])<=0.11
            and _distance(lat,lon,record["latitude"],record["longitude"])<=5):
        return None
    if not any(_distance(*CENTER,lat,lon)<=radius and m>=minimum for radius,minimum in RULES):
        return None
    result = dict(id=uid,eventTime=t,latitude=lat,longitude=lon,magnitude=m)
    try:
        depth = float(origin.findtext("depth/value")) / 1000
        if 0 <= depth <= 750:
            result["depthKm"] = depth
    except (TypeError, ValueError):
        pass
    return result


def dispatch(events, get_meta, set_meta, send, now):
    if not events:
        return 0
    history = read_history(get_meta, now)
    direct = direct_history(get_meta)
    sent = 0
    for e in events:
        uid = e["id"]
        if not ID.fullmatch(uid) or not 0 <= now-e["eventTime"] <= AGE:
            continue
        item = dict(e,source="gfz",ids={"gfz":uid})
        if any(exact(item,x) or probable(item,x) for x in history+direct):
            continue
        payload = dict(title=f"DR Radar · SISMO PRELIMINAR · M{e['magnitude']:.1f}",
                       body="GEOFON (GFZ/GEVN) reportó un sismo en la región de República Dominicana. Datos sujetos a revisión.",
                       url="https://geofon.gfz.de/eqinfo/event.php?id="+uid,
                       tag="dr-seismic-prelim-"+uid,category="earthquake")
        delivered, _ = send(payload)
        if delivered:
            remember(history,item,now,set_meta)
            sent += 1
    return sent
