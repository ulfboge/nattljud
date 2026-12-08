"""Artportalen via Artdatabankens API (Species Observation System, SOS): hämtar fynd som du själv har
rapporterat (filtret reportedByMe), så att de kommer med på sidan utan Excel-export.

Kräver
  - API-nyckel (subscription key) för produkten Species Observation System, api-portal.artdatabanken.se
  - klient-id och klienthemlighet från SLU Artdatabanken (support), med retur-URL
    http://localhost:8765/callback
  - en refresh-token, som du får genom att logga in en gång:  python scripts/artportalen_api.py login

Uppgifterna läses från miljövariabler (GitHub Actions) eller från .sos/config.json (lokalt, ej i git):
  SOS_API_KEY, SOS_CLIENT_ID, SOS_CLIENT_SECRET, SOS_REFRESH_TOKEN
Refresh-token byts ut vid varje användning. Den nya sparas i .sos/token.json och, om SOS_TOKEN_OUT är
satt (Actions), i den filen så att arbetsflödet kan uppdatera hemligheten.

Bara publika fynd hämtas (skyddade fynd kommer aldrig med). Senaste resultatet sparas i
data/artportalen_api.json, så att sidan går att bygga även utan nycklar.

  python scripts/artportalen_api.py login   # logga in i webbläsaren, spara refresh-token
  python scripts/artportalen_api.py test    # hämta och skriv ut antal fynd
"""
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_DIR = os.path.join(ROOT, ".sos")
CONF = os.path.join(CONF_DIR, "config.json")
TOKEN = os.path.join(CONF_DIR, "token.json")
CACHE = os.path.join(ROOT, "data", "artportalen_api.json")

AUTH = "https://useradmin-auth.slu.se/connect/authorize"
TOKEN_URL = "https://useradmin-auth.slu.se/connect/token"
API = "https://api.artdatabanken.se/species-observation-system/v1"
SCOPE = "openid offline_access SOS.Observations.Protected"
REDIRECT = "http://localhost:8765/callback"
TZ = ZoneInfo("Europe/Stockholm")


def _conf():
    c = {}
    if os.path.exists(CONF):
        with open(CONF, encoding="utf-8") as f:
            c.update(json.load(f))
    if os.path.exists(TOKEN):
        with open(TOKEN, encoding="utf-8") as f:
            c["SOS_REFRESH_TOKEN"] = json.load(f).get("refresh_token") or c.get("SOS_REFRESH_TOKEN")
    for k in ("SOS_API_KEY", "SOS_CLIENT_ID", "SOS_CLIENT_SECRET", "SOS_REFRESH_TOKEN"):
        v = os.environ.get(k, "").strip("\ufeff \r\n\t")  # gh secret set via pipe kan ge BOM/radbrytning
        if v:
            c[k] = v
    return c


def _post_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _save_refresh(tok):
    os.makedirs(CONF_DIR, exist_ok=True)
    with open(TOKEN, "w", encoding="utf-8") as f:
        json.dump({"refresh_token": tok, "saved": datetime.now(TZ).isoformat(timespec="seconds")}, f)
    out = os.environ.get("SOS_TOKEN_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(tok)


def _access_token(c):
    data = {"grant_type": "refresh_token", "refresh_token": c["SOS_REFRESH_TOKEN"], "client_id": c["SOS_CLIENT_ID"]}
    if c.get("SOS_CLIENT_SECRET"):
        data["client_secret"] = c["SOS_CLIENT_SECRET"]
    t = _post_form(TOKEN_URL, data)
    if t.get("refresh_token") and t["refresh_token"] != c["SOS_REFRESH_TOKEN"]:
        _save_refresh(t["refresh_token"])
    return t["access_token"]


def _search(c, access):
    body = json.dumps({"dataProvider": {"ids": [1]}, "reportedByMe": True, "occurrenceStatus": "Present",
                       "output": {"fieldSet": "Extended"}}).encode()
    headers = {"Ocp-Apim-Subscription-Key": c["SOS_API_KEY"], "Authorization": f"Bearer {access}",
               "Content-Type": "application/json"}
    out, cursor = [], None
    while True:
        q = {"take": 1000, "sortBy": "modified", "sortOrder": "Asc", "sensitiveObservations": "false"}
        if cursor:
            q["cursor"] = cursor
        req = urllib.request.Request(f"{API}/Observations/SearchByCursor?{urllib.parse.urlencode(q)}",
                                     data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as r:
            page = json.load(r)
        out += page.get("records") or []
        cursor = page.get("nextCursor")
        if not cursor:
            return out


def _g(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def _convert(rec):
    """SOS-post -> samma form som artportalen_fynd.read()."""
    oid = _g(rec, "occurrence", "occurrenceId") or ""
    digits = oid.rsplit(":", 1)[-1]
    if not digits.isdigit():
        return None
    if (_g(rec, "occurrence", "sensitivityCategory") or 0) > 1:
        return None
    start = _g(rec, "event", "startDate") or ""
    try:
        dt = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(TZ)
        date, time = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
    except ValueError:
        date, time = start[:10], ""
    if time == "00:00":  # Artportalen sätter 00:00 när ingen tid är angiven
        time = ""
    place = _g(rec, "location", "locality") or ""
    kommun = _g(rec, "location", "municipality", "name") or ""
    if kommun and kommun not in place:
        place = f"{place}, {kommun}" if place else kommun
    lat, lon = _g(rec, "location", "decimalLatitude"), _g(rec, "location", "decimalLongitude")
    acc = _g(rec, "location", "coordinateUncertaintyInMeters")
    antal = _g(rec, "occurrence", "organismQuantity") or _g(rec, "occurrence", "individualCount") or ""
    enhet = _g(rec, "occurrence", "organismQuantityUnit", "value") or ""
    return {"id": int(digits), "sci": _g(rec, "taxon", "scientificName") or "",
            "sv": _g(rec, "taxon", "vernacularName") or "", "date": date, "time": time,
            "lat": round(lat, 6) if lat is not None else None, "lon": round(lon, 6) if lon is not None else None,
            "acc": int(acc) if acc else None, "place": place,
            "count": " ".join(str(x) for x in (antal, enhet) if x)}


def _read_cache():
    if os.path.exists(CACHE):
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f).get("fynd", [])
    return []


def read():
    """Egna fynd från API:t; faller tillbaka på senast sparade resultat om nycklar saknas eller anropet
    misslyckas. Returnerar en lista i samma form som artportalen_fynd.read()."""
    c = _conf()
    missing = [k for k in ("SOS_API_KEY", "SOS_CLIENT_ID", "SOS_REFRESH_TOKEN") if not c.get(k)]
    if missing:
        cached = _read_cache()
        if cached:
            print(f"  Artportalen-API: inga nycklar – använder sparade {len(cached)} fynd")
        return cached
    try:
        recs = _search(c, _access_token(c))
    except (urllib.error.URLError, KeyError, ValueError) as e:
        body = e.read().decode(errors="replace")[:300] if isinstance(e, urllib.error.HTTPError) else ""
        print(f"  Artportalen-API: misslyckades ({e}) {body} – använder sparade fynd")
        return _read_cache()
    fynd = sorted((f for f in map(_convert, recs) if f and f["sci"]), key=lambda f: (f["date"], f["time"], f["id"]))
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump({"källa": "Artdatabanken SOS, reportedByMe", "fynd": fynd}, f, ensure_ascii=False, indent=1)
    print(f"  Artportalen-API: {len(fynd)} egna fynd")
    return fynd


def login():
    c = _conf()
    for k in ("SOS_CLIENT_ID",):
        if not c.get(k):
            sys.exit(f"Saknar {k}. Lägg det i {CONF} eller som miljövariabel.")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = AUTH + "?" + urllib.parse.urlencode({
        "client_id": c["SOS_CLIENT_ID"], "response_type": "code", "scope": SCOPE, "redirect_uri": REDIRECT,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<p>Klart – du kan stänga fliken.</p>".encode())
            threading.Thread(target=self.server.shutdown).start()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 8765), H)
    print("Öppnar inloggningen i webbläsaren. Om inget händer, öppna:\n" + url)
    webbrowser.open(url)
    srv.serve_forever()
    if got.get("state") != state or "code" not in got:
        sys.exit(f"Inloggningen gav inget giltigt svar: {got}")
    data = {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT,
            "client_id": c["SOS_CLIENT_ID"], "code_verifier": verifier}
    if c.get("SOS_CLIENT_SECRET"):
        data["client_secret"] = c["SOS_CLIENT_SECRET"]
    t = _post_form(TOKEN_URL, data)
    if not t.get("refresh_token"):
        sys.exit("Fick ingen refresh-token (scopet offline_access saknas för klienten?). Svar: "
                 + ", ".join(t.keys()))
    _save_refresh(t["refresh_token"])
    print(f"Refresh-token sparad i {TOKEN}.")
    print("Lägg den som hemlighet i GitHub, t.ex.:  gh secret set SOS_REFRESH_TOKEN < .sos/token.txt")
    with open(os.path.join(CONF_DIR, "token.txt"), "w", encoding="utf-8") as f:
        f.write(t["refresh_token"])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "test"
    if cmd == "login":
        login()
    else:
        f = read()
        print(f"{len(f)} fynd", *(f"{x['date']} {x['sv'] or x['sci']} – {x['place']}" for x in f[-10:]), sep="\n")
