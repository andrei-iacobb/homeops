#!/usr/bin/env python3
"""vehicle-check: UK vehicle lookup service (pure Python stdlib, single file).

GET /                    website: registration box only
GET /report?reg=<VRM>    PDF report (rendered by a Gotenberg sidecar), no auth
GET /v1/check/<VRM>      JSON report, needs "Authorization: Bearer <cliproxy key>"
    &refresh=1   force a new paid Vehicle Data Global lookup (ignores cache)
    &ai=0        skip the AI analysis (faults, checklist, price view)
    &raw=1       include the raw VDG payloads
GET /v1/vehicles         every stored reg (same auth)
GET /healthz             liveness, free

Every paid lookup is stored in SQLite (DB_PATH) and kept forever, so a reg is
never bought twice; refresh=1 buys a new lookup and keeps the old one as history.

The JSON API accepts the same key used for cliproxy (LLM_API_KEY), or API_TOKENS if set.

Data: Vehicle Data Global r2 packages (paid per call, cached per VRM on disk).
AI:   an OpenAI-compatible chat endpoint (cliproxy) adds common engine/model
      faults, a buying checklist and a price view. That part is general model
      knowledge, not lookup data, and is labelled as such.
"""
import base64, datetime as dt, glob, sqlite3, hashlib, hmac, html, json, os, re, subprocess, sys, tempfile, threading, time, traceback, uuid
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
VDG_API_KEY = os.environ.get("VDG_API_KEY", "")
VDG_BASE_URL = os.environ.get("VDG_BASE_URL", "https://uk.api.vehicledataglobal.com/r2/lookup")
API_TOKENS = [t.strip() for t in os.environ.get("API_TOKENS", "").split(",") if t.strip()]
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-sonnet-5-6")
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "150"))
GOTENBERG_URL = os.environ.get("GOTENBERG_URL", "").rstrip("/")
CHROME_PATH = os.environ.get("CHROME_PATH", "")
CACHE_DIR = os.environ.get("CACHE_DIR", "/data")
DB_PATH = os.environ.get("DB_PATH", os.path.join(CACHE_DIR, "vehicles.db"))
# 0 = keep forever: a reg is only ever bought once unless refresh=1 is passed.
CACHE_TTL_DAYS = float(os.environ.get("CACHE_TTL_DAYS", "0"))

# VehicleDetailsWithImage already contains VehicleDetails + ModelDetails.
PRIMARY = "VehicleDetailsWithImage"
SECONDARY = ["MotHistoryDetails", "SpecAndOptionsDetails", "TyreDetails", "BatteryDetails", "ValuationDetails"]
VRM_RE = re.compile(r"^[A-Z0-9]{2,8}$")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def log(msg):
    print(f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def vrm_lock(vrm):
    with _locks_guard:
        return _locks.setdefault(vrm, threading.Lock())


def g(o, *path, default=None):
    for p in path:
        if isinstance(o, dict):
            o = o.get(p)
        elif isinstance(o, list) and isinstance(p, int) and -len(o) <= p < len(o):
            o = o[p]
        else:
            return default
        if o is None:
            return default
    return o


def pdate(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def fdate(s):
    d = pdate(s)
    return d.strftime("%d %b %Y") if d else "—"


def to_int(v):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


# ───────────────────────────── Vehicle Data Global ─────────────────────────────

class LookupError_(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def vdg_call(package, vrm):
    q = urllib.parse.urlencode({"packagename": package, "apikey": VDG_API_KEY, "vrm": vrm})
    req = urllib.request.Request(f"{VDG_BASE_URL}?{q}", headers={"Accept": "application/json", "User-Agent": "vehicle-check/1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = json.load(e)
        except Exception:
            raise LookupError_(502, f"{package}: HTTP {e.code}") from None
    except Exception as e:  # never echo the URL: it carries the key
        raise LookupError_(502, f"{package}: {type(e).__name__}") from None
    cost = g(body, "BillingInformation", "TransactionCost")
    log(f"vdg {package} {vrm} status={g(body, 'ResponseInformation', 'StatusCode')} cost={cost}")
    return body


def fetch_image(url):
    if not url:
        return None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "vehicle-check/1"}), timeout=20) as r:
            ctype = r.headers.get("Content-Type", "image/png").split(";")[0]
            return {"mime": ctype, "b64": base64.b64encode(r.read()).decode()}
    except Exception as e:
        log(f"image fetch failed: {type(e).__name__}")
        return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
  id          INTEGER PRIMARY KEY,
  vrm         TEXT NOT NULL,
  fetched_at  TEXT NOT NULL,
  fetched_ts  REAL NOT NULL,
  cost_gbp    REAL,
  balance_gbp REAL,
  title       TEXT,
  payloads    TEXT NOT NULL,      -- raw VDG responses, JSON
  image       BLOB,
  image_mime  TEXT,
  ai          TEXT,               -- AI analysis, JSON
  ai_at       TEXT
);
CREATE INDEX IF NOT EXISTS lookups_vrm ON lookups (vrm, fetched_ts DESC);
"""


def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
    # one-off import of the old per-VRM JSON cache files
    for f in sorted(glob.glob(os.path.join(CACHE_DIR, "*.json"))):
        try:
            with open(f) as fh:
                d = json.load(fh)
            if not load_cache(d["vrm"]):
                save_lookup(d)
                log(f"imported {os.path.basename(f)} into db")
            os.replace(f, f + ".imported")
        except Exception as e:
            log(f"import of {os.path.basename(f)} failed: {type(e).__name__}")


def load_cache(vrm):
    with db() as c:
        row = c.execute("SELECT * FROM lookups WHERE vrm=? ORDER BY fetched_ts DESC LIMIT 1", (vrm,)).fetchone()
    if not row:
        return None
    return {"_id": row["id"], "vrm": row["vrm"], "fetched_at": row["fetched_at"], "fetched_ts": row["fetched_ts"],
            "cost_gbp": row["cost_gbp"], "balance_gbp": row["balance_gbp"], "payloads": json.loads(row["payloads"]),
            "image": {"mime": row["image_mime"], "b64": base64.b64encode(row["image"]).decode()} if row["image"] else None,
            "ai": json.loads(row["ai"]) if row["ai"] else None}


def save_lookup(d):
    vd = g(d, "payloads", PRIMARY, "Results", "ModelDetails", "ModelIdentification", default={})
    title = " ".join(filter(None, [vd.get("Make"), vd.get("Model")])) or None
    img = d.get("image")
    with db() as c:
        cur = c.execute(
            "INSERT INTO lookups (vrm, fetched_at, fetched_ts, cost_gbp, balance_gbp, title, payloads, image, image_mime, ai, ai_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (d["vrm"], d["fetched_at"], d["fetched_ts"], d.get("cost_gbp"), d.get("balance_gbp"), title,
             json.dumps(d["payloads"]), base64.b64decode(img["b64"]) if img else None, img["mime"] if img else None,
             json.dumps(d["ai"]) if d.get("ai") else None, g(d, "ai", "_meta", "generated_at")))
        return cur.lastrowid


def save_ai(row_id, ai):
    with db() as c:
        c.execute("UPDATE lookups SET ai=?, ai_at=? WHERE id=?", (json.dumps(ai), g(ai, "_meta", "generated_at"), row_id))


def snapshot_loop():
    """Write a consistent copy of the DB daily at 04:00 so the VolSync backup
    (04:35) never captures a half-written SQLite file."""
    while True:
        now = dt.datetime.now()
        nxt = now.replace(hour=4, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += dt.timedelta(days=1)
        time.sleep((nxt - now).total_seconds())
        try:
            dst = os.path.join(os.path.dirname(DB_PATH), "vehicles-snapshot.db")
            if os.path.exists(dst + ".tmp"):
                os.remove(dst + ".tmp")
            with db() as c:
                c.execute("VACUUM INTO ?", (dst + ".tmp",))
            os.replace(dst + ".tmp", dst)
            log("db snapshot written")
        except Exception as e:
            log(f"db snapshot failed: {type(e).__name__}: {e}")


def list_vehicles():
    with db() as c:
        rows = c.execute(
            "SELECT vrm, MAX(title) AS title, MIN(fetched_at) AS first_checked, MAX(fetched_at) AS last_fetched,"
            " COUNT(*) AS lookups, ROUND(SUM(COALESCE(cost_gbp,0)),2) AS total_cost_gbp,"
            " MAX(ai IS NOT NULL) AS has_ai FROM lookups GROUP BY vrm ORDER BY last_fetched DESC").fetchall()
        total = c.execute("SELECT COUNT(DISTINCT vrm), COUNT(*), ROUND(SUM(COALESCE(cost_gbp,0)),2) FROM lookups").fetchone()
    return {"vehicles": total[0], "lookups": total[1], "total_cost_gbp": total[2],
            "items": [dict(r) | {"has_ai": bool(r["has_ai"])} for r in rows]}


def lookup(vrm, refresh=False):
    """Return cached or fresh VDG payloads. Paid: only called when cache is stale."""
    cached = load_cache(vrm)
    if cached and not refresh:
        age_days = (time.time() - cached.get("fetched_ts", 0)) / 86400
        if CACHE_TTL_DAYS <= 0 or age_days < CACHE_TTL_DAYS:
            cached["_cache"] = {"hit": True, "age_hours": round(age_days * 24, 1)}
            return cached
    if not VDG_API_KEY:
        raise LookupError_(503, "VDG_API_KEY not configured")
    first = vdg_call(PRIMARY, vrm)
    if not g(first, "ResponseInformation", "IsSuccessStatusCode"):
        msg = g(first, "ResponseInformation", "StatusMessage", default="lookup failed")
        code = g(first, "ResponseInformation", "StatusCode")
        raise LookupError_(404 if code in (1, 2, 3, 4, 5, 6, 7) or "not" in str(msg).lower() else 502, f"Vehicle Data Global: {msg}")
    payloads = {PRIMARY: first}
    with ThreadPoolExecutor(len(SECONDARY)) as ex:
        futs = {p: ex.submit(vdg_call, p, vrm) for p in SECONDARY}
        for p, f in futs.items():
            try:
                payloads[p] = f.result()
            except LookupError_ as e:
                payloads[p] = {"error": str(e)}
    img_url = g(first, "Results", "VehicleImageDetails", "VehicleImageList", 0, "ImageUrl")
    data = {
        "vrm": vrm,
        "fetched_ts": time.time(),
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "payloads": payloads,
        "image": fetch_image(img_url),
        "cost_gbp": round(sum(g(p, "BillingInformation", "TransactionCost", default=0) or 0 for p in payloads.values()), 2),
        "balance_gbp": min((g(p, "BillingInformation", "AccountBalance") for p in payloads.values()
                            if g(p, "BillingInformation", "AccountBalance") is not None), default=None),
        "ai": None,
    }
    data["_id"] = save_lookup(data)
    data["_cache"] = {"hit": False}
    return data


# ───────────────────────────── Normalised report ─────────────────────────────

def res(data, pkg, doc):
    return g(data, "payloads", pkg, "Results", doc) or {}


def build_report(data):
    vd = res(data, PRIMARY, "VehicleDetails")
    md = res(data, PRIMARY, "ModelDetails")
    mot = res(data, "MotHistoryDetails", "MotHistoryDetails")
    spec = res(data, "SpecAndOptionsDetails", "SpecAndOptionsDetails")
    tyre = res(data, "TyreDetails", "TyreDetails")
    batt = res(data, "BatteryDetails", "BatteryDetails")
    val = res(data, "ValuationDetails", "ValuationDetails")
    vi, vs, vh, dvt = g(vd, "VehicleIdentification", default={}), g(vd, "VehicleStatus", default={}), g(vd, "VehicleHistory", default={}), g(vd, "DvlaTechnicalDetails", default={})
    mi = g(md, "ModelIdentification", default={})
    ice = g(md, "Powertrain", "IceDetails", default={})
    ev = g(md, "Powertrain", "EvDetails", default={})
    tr = g(md, "Powertrain", "Transmission", default={})
    perf = g(md, "Performance", default={})
    ved = g(vs, "VehicleExciseDutyDetails", default={})

    tests = []
    for t in g(mot, "MotTestDetailsList", default=[]):
        tests.append({
            "date": t.get("TestDate"), "passed": t.get("TestPassed"), "retest": t.get("IsRetest"),
            "odometer": to_int(t.get("OdometerReading")), "unit": t.get("OdometerUnit"),
            "expiry": t.get("ExpiryDate"), "days_out_of_mot": t.get("DaysOutOfMot"),
            "items": [{"type": a.get("Type"), "text": a.get("Text"), "dangerous": a.get("IsDangerous")} for a in (t.get("AnnotationList") or [])],
        })
    latest = tests[0] if tests else None
    odos = [(t["date"], t["odometer"]) for t in reversed(tests) if t["odometer"] is not None and pdate(t["date"])]
    first_reg = vi.get("DateFirstRegistered")
    mileage = {"latest": odos[-1][1] if odos else None, "latest_date": odos[-1][0] if odos else None,
               "series": [{"date": d, "miles": m} for d, m in odos],
               "rollback": any(b[1] < a[1] for a, b in zip(odos, odos[1:])),
               "avg_per_year": None, "recent_per_year": None, "recent_since": None,
               "valuation_estimate": val.get("ValuationMileage")}
    if odos and pdate(first_reg):
        yrs = (pdate(odos[-1][0]) - pdate(first_reg)).days / 365.25
        if yrs > 0.5:
            mileage["avg_per_year"] = round(odos[-1][1] / yrs)
        cutoff = pdate(odos[-1][0]) - dt.timedelta(days=3 * 365 + 30)
        recent = [(d, m) for d, m in odos if pdate(d) >= cutoff]
        if len(recent) >= 2:
            ry = (pdate(recent[-1][0]) - pdate(recent[0][0])).days / 365.25
            if ry > 0.5:
                mileage["recent_per_year"] = round((recent[-1][1] - recent[0][1]) / ry)
                mileage["recent_since"] = recent[0][0]

    equipment = {}
    for x in g(spec, "FactoryEquipmentList", default=[]):
        names = equipment.setdefault(x.get("Category") or "Other", {})
        ds = names.setdefault(x.get("Name") or "—", [])
        if x.get("Description") and x["Description"] not in ds:
            ds.append(x["Description"])

    engine_number = vi.get("EngineNumber") or ""
    m = re.match(r"^([A-Z]{3,4})", engine_number.replace(" ", ""))
    report = {
        "vrm": data["vrm"],
        "title": " ".join(filter(None, [mi.get("Make") or vi.get("DvlaMake"), mi.get("Model") or vi.get("DvlaModel")])),
        "identity": {
            "vin": vi.get("Vin"), "engine_number": engine_number or None, "engine_code_guess": m.group(1) if m else None,
            "dvla_make": vi.get("DvlaMake"), "dvla_model": vi.get("DvlaModel"), "body": vi.get("DvlaBodyType"),
            "fuel": vi.get("DvlaFuelType"), "wheel_plan": vi.get("DvlaWheelPlan"),
            "first_registered": first_reg, "first_registered_uk": vi.get("DateFirstRegisteredInUk"),
            "manufactured": vi.get("DateOfManufacture"), "year": vi.get("YearOfManufacture"),
            "used_before_first_reg": vi.get("VehicleUsedBeforeFirstRegistration"),
            "ukvd_id": vd.get("UkvdId"), "uvc": g(data, "payloads", "MotHistoryDetails", "Results", "VehicleCodes", "Uvc"),
        },
        "status": {
            "imported": vs.get("IsImported"), "imported_from_ni": vs.get("IsImportedFromNi"),
            "imported_outside_eu": vs.get("IsImportedFromOutsideEu"), "date_imported": vs.get("DateImported"),
            "exported": vs.get("IsExported"), "date_exported": vs.get("DateExported"),
            "scrapped": vs.get("IsScrapped"), "unscrapped": vs.get("IsUnscrapped"), "date_scrapped": vs.get("DateScrapped"),
            "certificate_of_destruction": vs.get("CertificateOfDestructionIssued"),
            "cherished_transfer_marker": vs.get("DvlaCherishedTransferMarker"),
            "co2_gkm": ved.get("DvlaCo2"), "ved_band": ved.get("DvlaBand"),
            "ved_12m_gbp": g(ved, "VedRate", "Standard", "TwelveMonths"), "ved_6m_gbp": g(ved, "VedRate", "Standard", "SixMonths"),
        },
        "history": {
            "colour": g(vh, "ColourDetails", default={}),
            "previous_keepers": g(vh, "KeeperChangeList", 0, "NumberOfPreviousKeepers"),
            "keeper_changes": g(vh, "KeeperChangeList", default=[]),
            "plate_changes": g(vh, "PlateChangeList", default=[]),
            "v5c_issued": [c.get("IssueDate") for c in g(vh, "V5cCertificateList", default=[])],
        },
        "mot": {"due": mot.get("MotDueDate"), "latest_test": mot.get("LatestTestDate"), "tests": tests,
                "available": bool(mot)},
        "mileage": mileage,
        "model": {
            "make": mi.get("Make"), "range": mi.get("Range"), "model": mi.get("Model"), "variant": mi.get("ModelVariant"),
            "series": mi.get("Series"), "mark": mi.get("Mark"), "production_start": mi.get("StartDate"), "production_end": mi.get("EndDate"),
            "country_of_origin": mi.get("CountryOfOrigin"), "platform": g(md, "BodyDetails", "PlatformName"),
            "type_approval": g(md, "ModelClassification", "TypeApprovalCategory"), "vehicle_class": g(md, "ModelClassification", "VehicleClass"),
            "body": g(md, "BodyDetails", default={}), "dimensions": g(md, "Dimensions", default={}), "weights": g(md, "Weights", default={}),
            "powertrain_type": g(md, "Powertrain", "PowertrainType"), "fuel": g(md, "Powertrain", "FuelType"),
            "engine": ice, "ev": ev, "transmission": tr,
            "performance": perf, "ncap": g(md, "Safety", "EuroNcap", default={}), "emissions": g(md, "Emissions", default={}),
            "dvla_technical": dvt,
        },
        "tyres": g(tyre, "TyreDetailsList", default=[]),
        "batteries": g(batt, "StarterBatteryList", default=[]),
        "valuation": {"figures": g(val, "ValuationFigures", default={}), "mileage": val.get("ValuationMileage"),
                      "at": val.get("ValuationTime"), "description": val.get("VehicleDescription"), "book": val.get("ValuationBook")},
        "equipment": equipment,
        "image_view": g(data, "payloads", PRIMARY, "Results", "VehicleImageDetails", "VehicleImageList", 0, "ViewAngle"),
        "meta": {"fetched_at": data.get("fetched_at"), "lookup_cost_gbp": data.get("cost_gbp"),
                 "vdg_balance_gbp": data.get("balance_gbp"), "cache": data.get("_cache"),
                 "package_errors": {p: v["error"] for p, v in data["payloads"].items() if isinstance(v, dict) and "error" in v}
                                   | {p: g(v, "ResponseInformation", "StatusMessage") for p, v in data["payloads"].items()
                                      if isinstance(v, dict) and "error" not in v and g(v, "ResponseInformation", "IsSuccessStatusCode") is False}},
    }
    report["flags"] = build_flags(report)
    return report


def build_flags(r):
    f = []
    s, h, mot, mil = r["status"], r["history"], r["mot"], r["mileage"]
    add = lambda lvl, txt: f.append({"level": lvl, "text": txt})
    if s.get("scrapped") or s.get("certificate_of_destruction"):
        add("bad", "Recorded as scrapped / certificate of destruction issued")
    elif s.get("scrapped") is False:
        add("ok", "Not recorded as scrapped / no certificate of destruction")
    if s.get("unscrapped"):
        add("bad", "Recorded as unscrapped (returned to the road after being scrapped)")
    if s.get("exported"):
        add("bad", f"Recorded as exported ({fdate(s.get('date_exported'))})")
    elif s.get("exported") is False:
        add("ok", "Not exported")
    if s.get("imported"):
        add("warn", f"Imported vehicle ({fdate(s.get('date_imported'))})")
    elif s.get("imported") is False:
        add("ok", "Not imported (UK-supplied)")
    cc = g(h, "colour", "NumberOfColourChanges")
    if cc:
        add("warn", f"{cc} colour change(s): {g(h, 'colour', 'OriginalColour')} → {g(h, 'colour', 'CurrentColour')}")
    elif cc == 0:
        add("ok", f"No colour changes (original {str(g(h, 'colour', 'OriginalColour', default='')).title()})")
    pk = h.get("previous_keepers")
    if pk is not None:
        last = g(h, "keeper_changes", 0, "KeeperStartDate")
        add("warn" if pk >= 5 else "ok", f"{pk} previous keepers" + (f"; latest keeper change {fdate(last)}" if last else ""))
        if last and (dt.datetime.now(dt.timezone.utc) - pdate(last)).days < 120:
            add("warn", f"Current keeper only since {fdate(last)} (under 4 months)")
    pcs = h.get("plate_changes") or []
    if pcs:
        add("warn", f"{len(pcs)} plate transfer(s); current plate assigned {fdate(pcs[-1].get('DateOfTransaction'))}")
    else:
        add("ok", "No plate changes on record")
    tests = mot.get("tests") or []
    if tests:
        due = pdate(mot.get("due"))
        if due and due > dt.datetime.now(dt.timezone.utc):
            add("ok", f"MOT valid until {fdate(mot.get('due'))}")
        elif due:
            add("bad", f"MOT expired {fdate(mot.get('due'))}")
        latest = tests[0]
        if latest["items"]:
            kinds = sorted({i["type"].title() for i in latest["items"] if i.get("type")})
            add("warn", f"{len(latest['items'])} item(s) on the latest MOT ({', '.join(kinds)})")
        else:
            add("ok", f"Latest MOT ({fdate(latest['date'])}) had no advisories or defects")
        dang = [t for t in tests if any((i.get("type") or "").upper() in ("DANGEROUS", "MAJOR") or i.get("dangerous") for i in t["items"])]
        if dang:
            add("warn", f"Major/dangerous defects recorded at {len(dang)} test(s), most recently {fdate(dang[0]['date'])}")
        gap = [t for t in tests if (t.get("days_out_of_mot") or 0) > 60]
        if gap:
            add("warn", f"Ran out of MOT for {gap[0]['days_out_of_mot']} days before the {fdate(gap[0]['date'])} test (possibly SORN/off road)")
        short = [t for t in tests if not t.get("retest") and 7 < (t.get("days_out_of_mot") or 0) <= 60]
        if short:
            add("warn", f"MOT lapsed 1–8 weeks before {len(short)} test(s)")
    elif mot.get("available"):
        add("info", "No MOT tests on record (may be under 3 years old)")
    if mil.get("series"):
        add("bad" if mil.get("rollback") else "ok",
            "Odometer reading decreased between MOTs" if mil.get("rollback") else "Odometer readings increase at every MOT (no rollback seen)")
    return f


# ───────────────────────────── AI analysis via cliproxy ─────────────────────────────

AI_SCHEMA = """{
  "summary": "2-4 sentence plain-English buyer verdict for THIS car",
  "engine": {"family": "engine family/name", "code": "engine code if known", "notes": "one or two sentences"},
  "engine_faults": [{"title": "", "severity": "high|medium|low", "detail": "", "symptoms": "", "how_to_check": "", "typical_cost_gbp": "e.g. £600–£1,000"}],
  "vehicle_faults": [{"title": "", "area": "gearbox|suspension|brakes|electrics|body|interior|other", "severity": "high|medium|low", "detail": "", "how_to_check": "", "typical_cost_gbp": ""}],
  "this_car_observations": [{"title": "", "detail": "what the MOT history / data shows for this specific car and why it matters"}],
  "inspection_checklist": ["short actionable item"],
  "cold_start_video_checks": ["what to ask for / listen for in a seller's cold-start video"],
  "price": {"fair_private_low_gbp": 0, "fair_private_high_gbp": 0, "commentary": "", "negotiation_points": [""]},
  "running_costs": {"insurance_group_estimate": "", "fuel_economy_real_world_mpg": "", "notes": ""}
}"""


def ai_prompt(r):
    m = r["model"]
    tests = [{"date": (t["date"] or "")[:10], "passed": t["passed"], "retest": t["retest"], "miles": t["odometer"],
              "days_out_of_mot": t["days_out_of_mot"], "items": [f"{i['type']}: {i['text']}" for i in t["items"]]} for t in r["mot"]["tests"]]
    facts = {
        "vrm": r["vrm"], "make": m.get("make"), "model": m.get("model"), "variant": m.get("variant"), "series": m.get("series"),
        "mark": m.get("mark"), "production": [m.get("production_start"), m.get("production_end")],
        "first_registered": r["identity"]["first_registered"], "engine_number": r["identity"]["engine_number"],
        "engine_code_guess": r["identity"]["engine_code_guess"], "engine": m.get("engine"), "ev": m.get("ev"),
        "transmission": m.get("transmission"), "power": g(m, "performance", "Power"), "fuel": m.get("fuel"),
        "body": r["identity"]["body"], "colour": g(r, "history", "colour", "CurrentColour"),
        "previous_keepers": r["history"]["previous_keepers"], "keeper_changes": r["history"]["keeper_changes"],
        "plate_changes": len(r["history"]["plate_changes"]), "mileage": {k: v for k, v in r["mileage"].items() if k != "series"},
        "mot_due": r["mot"]["due"], "mot_tests": tests, "valuation_gbp": r["valuation"]["figures"],
        "valuation_mileage": r["valuation"]["mileage"], "ved_12m_gbp": r["status"]["ved_12m_gbp"],
        "flags": [x["text"] for x in r["flags"]], "today": dt.date.today().isoformat(),
    }
    return (
        "You are an experienced UK used-car inspector and mechanic advising a private buyer.\n"
        "Using the lookup data below plus your general knowledge of this make, model, generation and engine, "
        "return ONLY a JSON object (no prose, no code fences) matching this shape:\n"
        f"{AI_SCHEMA}\n\nRules:\n"
        "- Faults must be specific to this engine family / model generation, the well-known real issues, ordered by importance. 4-8 engine faults, 4-8 vehicle faults.\n"
        "- Tie observations to this car's actual MOT items, mileage, keepers and gaps. Don't invent history that isn't in the data.\n"
        "- Price: start from the valuation figures, adjust for condition signals in the latest MOT and mileage; give a fair private-sale range in whole GBP.\n"
        "- UK spelling, GBP, miles. Be concrete and concise. If unsure of something, say so rather than guess.\n\n"
        f"LOOKUP DATA:\n{json.dumps(facts, default=str)}"
    )


def ai_analyse(r):
    if not (LLM_BASE_URL and LLM_API_KEY):
        return {"error": "AI not configured"}
    body = {"model": LLM_MODEL, "max_tokens": 6000, "temperature": 0.2,
            "messages": [{"role": "user", "content": ai_prompt(r)}]}
    req = urllib.request.Request(f"{LLM_BASE_URL}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {LLM_API_KEY}"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            out = json.load(resp)
        text = g(out, "choices", 0, "message", "content") or ""
        if isinstance(text, list):
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        s, e = text.find("{"), text.rfind("}")
        parsed = json.loads(text[s:e + 1])
        parsed["_meta"] = {"model": LLM_MODEL, "seconds": round(time.time() - t0, 1),
                           "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                           "source": "AI model general knowledge + this car's lookup data; not part of the Vehicle Data Global lookup"}
        log(f"ai ok {r['vrm']} {parsed['_meta']['seconds']}s")
        return parsed
    except Exception as e:
        log(f"ai failed {r['vrm']}: {type(e).__name__}: {str(e)[:200]}")
        return {"error": f"AI analysis failed: {type(e).__name__}"}


# ───────────────────────────── HTML / PDF ─────────────────────────────

def e(v):
    return html.escape("—" if v is None or v == "" else str(v))


def yn(b):
    return "—" if b is None else ("Yes" if b else "No")


def gbp(n):
    try:
        return f"£{float(n):,.0f}"
    except (TypeError, ValueError):
        return "—"


def kv(rows):
    rows = [(k, v) for k, v in rows if v not in (None, "", "—")]
    if not rows:
        return '<p class="muted">Not available.</p>'
    return '<table class="kv">' + "".join(f"<tr><th>{e(k)}</th><td>{v if isinstance(v, Raw) else e(v)}</td></tr>" for k, v in rows) + "</table>"


class Raw(str):
    pass


def join(*parts, sep=" "):
    p = [str(x) for x in parts if x not in (None, "", "None")]
    return sep.join(p) if p else None


def unit(v, u):
    return None if v in (None, "") else f"{v} {u}"


def mileage_svg(series):
    pts = [(pdate(p["date"]).timestamp(), p["miles"]) for p in series]
    if len(pts) < 2:
        return ""
    x0, x1 = pts[0][0], pts[-1][0]
    if x1 <= x0:
        return ""
    W, H, PL, PR, PT, PB = 680, 200, 54, 16, 14, 28
    step = 20000 if max(v for _, v in pts) <= 80000 else 40000
    ymax = max(step, -(-max(v for _, v in pts) // step) * step)
    X = lambda ts: PL + (ts - x0) / (x1 - x0) * (W - PL - PR)
    Y = lambda v: PT + (1 - v / ymax) * (H - PT - PB)
    o = [f'<svg viewBox="0 0 {W} {H}" class="chart" xmlns="http://www.w3.org/2000/svg">']
    for gv in range(0, ymax + 1, step):
        o.append(f'<line x1="{PL}" x2="{W-PR}" y1="{Y(gv):.1f}" y2="{Y(gv):.1f}" class="grid"/><text x="{PL-8}" y="{Y(gv)+4:.1f}" text-anchor="end" class="ax">{gv//1000}k</text>')
    y0, y1 = dt.datetime.fromtimestamp(x0).year, dt.datetime.fromtimestamp(x1).year
    stepy = 1 if y1 - y0 <= 7 else 2
    for yr in range(y0 + 1, y1 + 1, stepy):
        ts = dt.datetime(yr, 1, 1, tzinfo=dt.timezone.utc).timestamp()
        if x0 <= ts <= x1:
            o.append(f'<text x="{X(ts):.1f}" y="{H-8}" text-anchor="middle" class="ax">{yr}</text>')
    c = [(X(t), Y(v)) for t, v in pts]
    o.append('<polyline fill="none" class="line" points="' + " ".join(f"{a:.1f},{b:.1f}" for a, b in c) + '"/>')
    o += [f'<circle cx="{a:.1f}" cy="{b:.1f}" r="3" class="dot"/>' for a, b in c]
    o.append(f'<text x="{c[-1][0]-6:.1f}" y="{c[-1][1]-8:.1f}" text-anchor="end" class="lab">{pts[-1][1]:,} mi</text></svg>')
    return "".join(o)


CSS = """
@page { size: A4; margin: 14mm 13mm 16mm; }
* { box-sizing: border-box; }
body { font-family: -apple-system, "Helvetica Neue", Helvetica, Arial, "Liberation Sans", sans-serif; color: #1c1f24; font-size: 9.6pt; line-height: 1.42; margin: 0; background: #fff; }
.wrap { max-width: 900px; margin: 0 auto; }
@media screen { body { padding: 16px; } }
h2 { font-size: 12.5pt; margin: 20px 0 8px; padding-bottom: 4px; border-bottom: 1.5px solid #1c1f24; break-after: avoid; }
h3 { font-size: 10.5pt; margin: 12px 0 6px; break-after: avoid; }
h4 { font-size: 9pt; margin: 0 0 3px; text-transform: uppercase; letter-spacing: .04em; color: #5b6270; }
.muted { color: #6b7280; }
.hdr { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.plate { display: inline-block; background: #f7d117; border: 2px solid #1c1f24; border-radius: 5px; font-family: "Arial Black", Arial, sans-serif; font-weight: 900; font-size: 22pt; padding: 2px 14px; letter-spacing: .06em; }
.sub { font-size: 11pt; margin-top: 6px; }
.meta { text-align: right; font-size: 8pt; color: #6b7280; }
.hero { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; align-items: center; margin-top: 10px; }
.hero img { width: 100%; }
.stats { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.stat { border: 1px solid #e3e5e9; border-radius: 6px; padding: 7px 9px; }
.stat .l { font-size: 7.6pt; color: #6b7280; text-transform: uppercase; letter-spacing: .04em; }
.stat .v { font-size: 12.5pt; font-weight: 650; }
ul.flags { list-style: none; padding: 0; margin: 0; columns: 2; column-gap: 18px; }
li.f { break-inside: avoid; padding: 3px 0 3px 16px; position: relative; }
.dotf { position: absolute; left: 0; top: 8px; width: 8px; height: 8px; border-radius: 50%; background: #2c6bd6; }
.f.ok .dotf { background: #1f9d55; } .f.warn .dotf { background: #d98b00; } .f.bad .dotf { background: #d1342f; }
table { border-collapse: collapse; width: 100%; }
.kv th { text-align: left; font-weight: 500; color: #5b6270; width: 44%; padding: 3px 8px 3px 0; vertical-align: top; }
.kv td { padding: 3px 0; font-weight: 550; }
.kv tr + tr th, .kv tr + tr td { border-top: 1px solid #eef0f3; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 22px; }
.grid3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 6px 18px; }
.blk { break-inside: avoid; }
.data th { text-align: left; font-size: 7.8pt; text-transform: uppercase; letter-spacing: .04em; color: #5b6270; font-weight: 600; border-bottom: 1px solid #c9cdd3; padding: 4px 6px; }
.data td { border-bottom: 1px solid #eef0f3; padding: 5px 6px; vertical-align: top; }
.data tr { break-inside: avoid; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.nw { white-space: nowrap; }
.b { display: inline-block; font-size: 7.3pt; font-weight: 650; padding: 0 5px; border-radius: 3px; text-transform: uppercase; letter-spacing: .03em; line-height: 1.6; }
.b.ok { background: #e3f4ea; color: #146c3b; } .b.bad { background: #fbe4e3; color: #a3221e; } .b.warn { background: #fdf0d5; color: #8a5800; } .b.info { background: #e8eef8; color: #2c4f86; }
.ann { margin: 1px 0; }
.chart { width: 100%; height: auto; }
.chart .grid { stroke: #e6e8ec; } .chart .ax { font-size: 9px; fill: #6b7280; }
.chart .line { stroke: #2c6bd6; stroke-width: 2; } .chart .dot { fill: #2c6bd6; } .chart .lab { font-size: 10px; font-weight: 700; fill: #1c1f24; }
.plate-s { font-family: Menlo, "DejaVu Sans Mono", monospace; font-weight: 700; }
.card { border: 1px solid #e3e5e9; border-radius: 6px; padding: 8px 10px; break-inside: avoid; margin-bottom: 8px; }
.cardh { font-weight: 700; margin-bottom: 4px; }
.barc { width: 45%; padding-left: 10px; }
.bar { height: 9px; background: #2c6bd6; border-radius: 2px; }
.val th { text-align: left; font-weight: 500; color: #3c424c; padding: 3px 0; }
.val td { padding: 3px 0; font-weight: 600; }
.eq { columns: 2; column-gap: 22px; }
.eqcat { break-inside: avoid; margin-bottom: 9px; }
.eqcat ul, ul.plain { margin: 0; padding-left: 14px; }
.eqcat li, ul.plain li { margin: 1px 0; }
.pb { break-before: page; }
.foot { margin-top: 18px; font-size: 7.6pt; color: #6b7280; border-top: 1px solid #e3e5e9; padding-top: 6px; }
.note { font-size: 8.2pt; color: #5b6270; margin: 4px 0 0; }
.ai { border-left: 3px solid #7c5cd6; padding-left: 10px; }
.aitag { display: inline-block; font-size: 7.3pt; font-weight: 700; color: #4b2fa6; background: #efeafc; border-radius: 3px; padding: 0 5px; margin-left: 6px; vertical-align: middle; text-transform: uppercase; letter-spacing: .03em; }
.fault { break-inside: avoid; padding: 6px 0; border-bottom: 1px solid #eef0f3; }
.fault .t { font-weight: 700; }
.fault .r { margin-top: 2px; }
.fault .r b { color: #5b6270; font-weight: 600; }
.verdict { font-size: 10.5pt; background: #f6f4fd; border-radius: 6px; padding: 9px 11px; }
@media screen and (max-width: 640px) { .hero, .grid2, .grid3 { grid-template-columns: 1fr; } ul.flags, .eq { columns: 1; } .meta { text-align: left; } }
"""


def render_html(r, data, ai):
    m, idn, st, hi, mot, mil, val = r["model"], r["identity"], r["status"], r["history"], r["mot"], r["mileage"], r["valuation"]
    eng, tr, perf, ncap, emi = m["engine"] or {}, m["transmission"] or {}, m["performance"] or {}, m["ncap"] or {}, m["emissions"] or {}
    body, dim, wt, dvt = m["body"] or {}, m["dimensions"] or {}, m["weights"] or {}, m["dvla_technical"] or {}
    tests = mot["tests"]
    latest = tests[0] if tests else None
    vrm = r["vrm"]
    plate = (vrm[:4] + " " + vrm[4:]) if len(vrm) == 7 and re.match(r"^[A-Z]{2}\d{2}[A-Z]{3}$", vrm) else vrm
    now = dt.datetime.now().strftime("%d %b %Y, %H:%M")
    fe = g(perf, "FuelEconomy", default={})
    sub = join(f"<b>{e(r['title'])}</b>" if r["title"] else None,
               f"{e(body.get('NumberOfDoors'))}-door {e(body.get('BodyStyle') or '').lower()}" if body.get("NumberOfDoors") else None,
               f"{e(eng.get('EngineCapacityLitres'))} L {e((m.get('fuel') or '').lower())}" if eng.get("EngineCapacityLitres") else e(m.get("fuel")),
               e((tr.get("TransmissionType") or "").lower()) or None,
               e(str(g(hi, "colour", "CurrentColour", default="")).title()) or None, sep=" · ") or ""

    img = data.get("image")
    img_html = (f'<div><img src="data:{e(img["mime"])};base64,{img["b64"]}" alt="Vehicle image">'
                f'<div class="note">Representative image ({e((r.get("image_view") or "").replace("_", " "))}), not a photo of this car.</div></div>') if img else "<div></div>"
    vf = val["figures"] or {}
    stats = [("First registered", fdate(idn["first_registered"])),
             ("Last MOT mileage", f"{mil['latest']:,} mi" if mil["latest"] is not None else None),
             ("MOT expires", fdate(mot["due"]) if mot["due"] else None),
             ("Previous keepers", hi["previous_keepers"]),
             ("Private (avg) value", gbp(vf.get("PrivateAverage")) if vf.get("PrivateAverage") else None),
             ("Road tax (12 mo)", join(gbp(st["ved_12m_gbp"]) if st["ved_12m_gbp"] is not None else None, f"band {st['ved_band']}" if st["ved_band"] else None, sep=" · "))]
    stats_html = "".join(f'<div class="stat"><div class="l">{e(k)}</div><div class="v">{e(v)}</div></div>' for k, v in stats if v not in (None, "—"))
    flags_html = "".join(f'<li class="f {e(x["level"])}"><span class="dotf"></span>{e(x["text"])}</li>' for x in r["flags"])

    # AI sections
    ai_html = ""
    if ai and not ai.get("error"):
        def faults(items, with_area=False):
            out = ""
            for x in items or []:
                sev = (x.get("severity") or "").lower()
                badge = f'<span class="b {"bad" if sev == "high" else "warn" if sev == "medium" else "info"}">{e(sev or "note")}</span>'
                area = f' <span class="muted">· {e(x.get("area"))}</span>' if with_area and x.get("area") else ""
                rows = "".join(f'<div class="r"><b>{lab}:</b> {e(x.get(k))}</div>' for lab, k in
                               (("Symptoms", "symptoms"), ("Check", "how_to_check"), ("Typical cost", "typical_cost_gbp")) if x.get(k))
                out += f'<div class="fault"><div class="t">{badge} {e(x.get("title"))}{area}</div><div class="r">{e(x.get("detail"))}</div>{rows}</div>'
            return out or '<p class="muted">None listed.</p>'
        pr = ai.get("price") or {}
        rc = ai.get("running_costs") or {}
        engine = ai.get("engine") or {}
        obs = "".join(f'<div class="fault"><div class="t">{e(o.get("title"))}</div><div class="r">{e(o.get("detail"))}</div></div>' for o in ai.get("this_car_observations") or [])
        li = lambda xs: "<ul class='plain'>" + "".join(f"<li>{e(x)}</li>" for x in xs or []) + "</ul>"
        ai_html = f"""
<h2 class="pb">Buyer's analysis <span class="aitag">AI</span></h2>
<div class="ai">
<p class="verdict">{e(ai.get("summary"))}</p>
<p class="note">Written by an AI model ({e(g(ai, "_meta", "model"))}) from general knowledge of this model and engine plus the lookup data above. It isn't part of the Vehicle Data Global record, so check anything important with a mechanic.</p>
<h3>Engine: {e(join(engine.get("family"), f"({engine.get('code')})" if engine.get("code") else None))}</h3>
{f'<p>{e(engine.get("notes"))}</p>' if engine.get("notes") else ""}
<h3>Common engine faults</h3>{faults(ai.get("engine_faults"))}
<h3>Common faults on this model</h3>{faults(ai.get("vehicle_faults"), True)}
<h3>What this car's history shows</h3>{obs or '<p class="muted">Nothing notable.</p>'}
<div class="grid2">
<div class="blk"><h3>Inspection checklist</h3>{li(ai.get("inspection_checklist"))}</div>
<div class="blk"><h3>Cold-start video: what to ask for</h3>{li(ai.get("cold_start_video_checks"))}</div>
</div>
<div class="grid2">
<div class="blk"><h3>Price view</h3>{kv([("Fair private price", join(gbp(pr.get("fair_private_low_gbp")), gbp(pr.get("fair_private_high_gbp")), sep=" – ") if pr.get("fair_private_low_gbp") else None)])}
<p>{e(pr.get("commentary"))}</p>{('<h4>Negotiation points</h4>' + li(pr.get("negotiation_points"))) if pr.get("negotiation_points") else ""}</div>
<div class="blk"><h3>Running costs</h3>{kv([("Insurance group (est.)", rc.get("insurance_group_estimate")), ("Real-world economy", rc.get("fuel_economy_real_world_mpg")), ("Road tax (12 mo)", gbp(st["ved_12m_gbp"]) if st["ved_12m_gbp"] is not None else None)])}<p>{e(rc.get("notes"))}</p></div>
</div>
</div>"""
    elif ai and ai.get("error"):
        ai_html = f'<h2>Buyer\'s analysis <span class="aitag">AI</span></h2><p class="muted">{e(ai["error"])}. The lookup data above is complete.</p>'

    def badge(t):
        t = (t or "").upper()
        c = {"DANGEROUS": "bad", "FAIL": "bad", "MAJOR": "bad", "PRS": "warn", "MINOR": "warn"}.get(t, "info")
        return f'<span class="b {c}">{e(t if t == "PRS" else t.title())}</span>'
    mot_rows = ""
    for t in tests:
        res_ = '<span class="b ok">Pass</span>' if t["passed"] else '<span class="b bad">Fail</span>'
        if t["retest"]:
            res_ += ' <span class="muted">retest</span>'
        notes = "".join(f'<div class="ann">{badge(a["type"])} {e(a["text"])}</div>' for a in t["items"]) or '<span class="muted">No advisories</span>'
        odo = f'{t["odometer"]:,} {e(t["unit"])}' if t["odometer"] is not None else "—"
        mot_rows += f'<tr><td class="nw">{fdate(t["date"])}</td><td class="nw">{res_}</td><td class="num nw">{odo}</td><td class="nw">{fdate(t["expiry"])}</td><td>{notes}</td></tr>'
    mot_html = (kv([("Status", Raw(('<span class="b ok">Valid</span> until ' if pdate(mot["due"]) and pdate(mot["due"]) > dt.datetime.now(dt.timezone.utc) else '<span class="b bad">Expired</span> ') + fdate(mot["due"])) if mot["due"] else None),
                    ("Tests on record", f'{len(tests)} ({sum(1 for t in tests if t["passed"])} pass, {sum(1 for t in tests if not t["passed"])} fail)')])
                + f'<table class="data" style="margin-top:8px"><tr><th>Date</th><th>Result</th><th class="num">Odometer</th><th>Expiry</th><th>Defects &amp; advisories</th></tr>{mot_rows}</table>') if tests else '<p class="muted">No MOT tests on record.</p>'

    keeper_rows = "".join(f'<tr><td class="nw">{fdate(k.get("KeeperStartDate"))}</td><td class="num">{e(k.get("NumberOfPreviousKeepers"))}</td><td class="nw">{fdate(k.get("PreviousKeeperDisposalDate"))}</td></tr>' for k in hi["keeper_changes"])
    plate_rows = "".join(f'<tr><td class="nw">{fdate(p.get("DateOfTransaction"))}</td><td class="plate-s">{e(p.get("PreviousVrm"))}</td><td>→</td><td class="plate-s">{e(p.get("CurrentVrm"))}</td><td class="muted">{e(p.get("TransferType"))}</td></tr>' for p in hi["plate_changes"])
    col = hi["colour"] or {}

    tyre_html = ""
    for t in r["tyres"]:
        f_, b_ = t.get("Front") or {}, t.get("Rear") or {}
        def tdesc(x):
            ty = x.get("Tyre") or {}
            p = g(ty, "Pressure", "TyrePressure", default={})
            return join(ty.get("SizeDescription"), join(ty.get("LoadIndex"), ty.get("SpeedIndex"), sep=""), f"· {p.get('Psi')} psi / {p.get('Bar')} bar" if p.get("Psi") else None)
        tag = '<span class="b ok">Standard fitment</span>' if t.get("IsStandardFitmentForVehicle") else '<span class="b info">Optional fitment</span>'
        tyre_html += f'''<div class="card"><div class="cardh">{e(g(f_, "Tyre", "SizeDescription"))} {tag}</div>{kv([
            ("Front tyre", tdesc(f_)), ("Rear tyre", tdesc(b_)),
            ("Rim", join(g(f_, "Rim", "SizeDescription"), f'ET{g(f_, "Rim", "OffsetMm")}' if g(f_, "Rim", "OffsetMm") is not None else None, sep=", ")),
            ("Run-flat", yn(g(f_, "Tyre", "IsRunFlat"))),
            ("Hub", join(f'PCD {g(t, "Hub", "Pcd")}' if g(t, "Hub", "Pcd") else None, f'centre bore {g(t, "Hub", "CenterBoreMm")} mm' if g(t, "Hub", "CenterBoreMm") else None, sep=", ")),
            ("Wheel bolts", join(g(t, "Fixing", "ThreadType"), unit(g(t, "Fixing", "TorqueNm"), "Nm"), sep=", "))])}</div>'''
    batt_rows = "".join(f'<tr><td><b>{e(b.get("BatteryCode"))}</b></td><td>{yn(b.get("StartStopCompatible"))}</td><td>{e(b.get("StartYear"))}–{e(b.get("EndYear"))}</td></tr>' for b in r["batteries"])

    order = [("OnTheRoad", "On the road (new)"), ("DealerForecourt", "Dealer forecourt"), ("TradeRetail", "Trade retail"), ("PrivateClean", "Private — clean"),
             ("PrivateAverage", "Private — average"), ("PartExchange", "Part exchange"), ("Auction", "Auction"), ("TradeAverage", "Trade — average"), ("TradePoor", "Trade — poor")]
    vmax = max([v for k, v in vf.items() if k != "OnTheRoad" and isinstance(v, (int, float))] or [1])
    val_rows = "".join(f'<tr><th>{lab}</th><td class="num">{gbp(vf.get(k))}</td><td class="barc">' +
                       ("" if k == "OnTheRoad" or not isinstance(vf.get(k), (int, float)) else f'<div class="bar" style="width:{vf[k]/vmax*100:.0f}%"></div>') + "</td></tr>"
                       for k, lab in order if vf.get(k) is not None)
    equip = "".join(f'<div class="eqcat"><h4>{e(c)}</h4><ul>' + "".join(f'<li><b>{e(n)}</b><span class="muted"> — {e("; ".join(ds))}</span></li>' for n, ds in names.items()) + "</ul></div>"
                    for c, names in r["equipment"].items())
    p = perf.get("Power") or {}
    tq = perf.get("Torque") or {}
    stt = perf.get("Statistics") or {}
    ev = m.get("ev") or {}
    engine_rows = [("Engine", join(eng.get("EngineDescription"), f"({eng.get('EngineManufacturer')})" if eng.get("EngineManufacturer") else None)),
                   ("Engine number", idn["engine_number"]), ("Capacity", unit(eng.get("EngineCapacityCc"), "cc")),
                   ("Layout", join(f"{eng.get('NumberOfCylinders')}-cyl" if eng.get("NumberOfCylinders") else None, (eng.get("CylinderArrangement") or "").lower() or None)),
                   ("Aspiration", eng.get("Aspiration")), ("Valvetrain", join(eng.get("ValveGear"), f"{eng.get('ValvesPerCylinder')} valves/cyl" if eng.get("ValvesPerCylinder") else None, sep=", ")),
                   ("Bore × stroke", f"{eng.get('BoreMm')} × {eng.get('StrokeMm')} mm" if eng.get("BoreMm") else None),
                   ("Gearbox", join(f"{tr.get('NumberOfGears')}-speed" if tr.get("NumberOfGears") else None, (tr.get("TransmissionType") or "").lower() or None)),
                   ("Drive", join(tr.get("DriveType"), f"{(tr.get('DrivingAxle') or '').lower()}-wheel drive" if tr.get("DrivingAxle") else None, sep=", ")),
                   ("Powertrain", m.get("powertrain_type"))]
    if ev:
        engine_rows += [(k.replace("Kwh", " kWh"), v) for k, v in ev.items() if isinstance(v, (str, int, float))][:8]

    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(vrm)} vehicle report</title><style>{CSS}</style></head><body><div class="wrap">
<div class="hdr"><div><span class="plate">{e(plate)}</span><div class="sub">{sub}</div></div>
<div class="meta">Full vehicle lookup<br>Generated {now}<br>Data fetched {fdate(r['meta']['fetched_at'])}<br>UKVD ID {e(idn['ukvd_id'])} · UVC {e(idn['uvc'])}</div></div>
<div class="hero">{img_html}<div class="stats">{stats_html}</div></div>

<h2>At a glance</h2><ul class="flags">{flags_html}</ul>
<p class="note">Covers DVLA status, keeper and plate history, MOT history, valuation and specification. It doesn't include outstanding finance, stolen-vehicle or insurance write-off (Cat S/N) checks.</p>
{f'<p class="note"><b>Packages that failed:</b> {e(", ".join(f"{k} ({v})" for k, v in r["meta"]["package_errors"].items()))}</p>' if r["meta"]["package_errors"] else ""}

<h2>Identity &amp; registration</h2><div class="grid2">
{kv([("Registration", vrm), ("VIN", idn["vin"]), ("Engine number", idn["engine_number"]), ("DVLA make / model", join(idn["dvla_make"], idn["dvla_model"])), ("DVLA body type", idn["body"]), ("DVLA fuel type", idn["fuel"]), ("Wheel plan", idn["wheel_plan"])])}
{kv([("Date of manufacture", fdate(idn["manufactured"])), ("Year of manufacture", idn["year"]), ("First registered", fdate(idn["first_registered"])), ("First registered in UK", fdate(idn["first_registered_uk"])), ("Used before first reg.", yn(idn["used_before_first_reg"])), ("Cherished transfer marker", yn(st["cherished_transfer_marker"]))])}
</div>
<h2>Vehicle status</h2><div class="grid2">
{kv([("Imported", yn(st["imported"])), ("Imported from NI", yn(st["imported_from_ni"])), ("Imported from outside EU", yn(st["imported_outside_eu"])), ("Date imported", fdate(st["date_imported"])), ("Exported", yn(st["exported"])), ("Date exported", fdate(st["date_exported"]))])}
{kv([("Scrapped", yn(st["scrapped"])), ("Unscrapped", yn(st["unscrapped"])), ("Certificate of destruction", yn(st["certificate_of_destruction"])), ("CO₂ (DVLA)", join(unit(st["co2_gkm"], "g/km"), f'band {st["ved_band"]}' if st["ved_band"] else None, sep=" · ")), ("Road tax", join(f'{gbp(st["ved_12m_gbp"])} / 12 months' if st["ved_12m_gbp"] is not None else None, f'{gbp(st["ved_6m_gbp"])} / 6 months' if st["ved_6m_gbp"] is not None else None, sep=" · "))])}
</div>

<h2>Ownership &amp; history</h2><div class="grid2">
<div class="blk"><h3>Keeper changes</h3>{'<table class="data"><tr><th>Keeper start</th><th class="num">Prev. keepers</th><th>Prior disposal</th></tr>' + keeper_rows + '</table><p class="note">The DVLA only returns the most recent keeper changes.</p>' if keeper_rows else '<p class="muted">None on record.</p>'}</div>
<div class="blk"><h3>Colour</h3>{kv([("Current colour", col.get("CurrentColour")), ("Original colour", col.get("OriginalColour")), ("Colour changes", col.get("NumberOfColourChanges")), ("Last colour change", fdate(col.get("LatestColourChangeDate")))])}
<h3>V5C logbooks issued</h3><div>{e(", ".join(fdate(x) for x in hi["v5c_issued"]) or None)}</div></div></div>
<h3>Plate changes</h3>{'<table class="data"><tr><th>Date</th><th>From</th><th></th><th>To</th><th>Type</th></tr>' + plate_rows + '</table>' if plate_rows else '<p class="muted">None on record.</p>'}

<h2>Mileage</h2>{mileage_svg(mil["series"]) or '<p class="muted">Not enough MOT readings to chart.</p>'}
<div class="grid3" style="margin-top:6px">
{kv([("Latest MOT reading", f'{mil["latest"]:,} mi ({fdate(mil["latest_date"])})' if mil["latest"] is not None else None)])}
{kv([("Lifetime average", f'{mil["avg_per_year"]:,} mi / year' if mil["avg_per_year"] else None)])}
{kv([(f'Since {fdate(mil["recent_since"])}', f'{mil["recent_per_year"]:,} mi / year' if mil["recent_per_year"] is not None else None)])}
</div>{f'<p class="note">Odometer readings come from MOT tests. The valuation uses an estimated current mileage of {mil["valuation_estimate"]:,} mi.</p>' if mil.get("valuation_estimate") else ""}

<h2 class="pb">MOT history</h2>{mot_html}

{ai_html}

<h2 class="pb">Model &amp; technical specification</h2><div class="grid2">
<div class="blk"><h3>Model</h3>{kv([("Make / range", join(m.get("make"), m.get("range"))), ("Model", m.get("model")), ("Variant", m.get("variant")), ("Series / mark", join(m.get("series"), f'Mk {m.get("mark")}' if m.get("mark") else None, sep=" · ")), ("Production", join(fdate(m.get("production_start")) if m.get("production_start") else None, fdate(m.get("production_end")) if m.get("production_end") else "present", sep=" – ") if m.get("production_start") else None), ("Built in", m.get("country_of_origin")), ("Platform", m.get("platform")), ("Type approval", m.get("type_approval")), ("Vehicle class", m.get("vehicle_class"))])}</div>
<div class="blk"><h3>Engine &amp; drivetrain</h3>{kv(engine_rows)}</div>
<div class="blk"><h3>Performance</h3>{kv([("Power", join(f'{p.get("Bhp"):.0f} bhp' if p.get("Bhp") else None, f'{p.get("Kw"):.0f} kW' if p.get("Kw") else None, f'@ {p.get("Rpm")} rpm' if p.get("Rpm") else None)), ("Torque", join(f'{tq.get("Nm"):.0f} Nm' if tq.get("Nm") else None, f'@ {tq.get("Rpm")} rpm' if tq.get("Rpm") else None)), ("0–60 mph", unit(stt.get("ZeroToSixtyMph"), "s")), ("Top speed", unit(stt.get("MaxSpeedMph"), "mph"))])}</div>
<div class="blk"><h3>Economy &amp; emissions</h3>{kv([("Urban", unit(fe.get("UrbanColdMpg"), "mpg")), ("Extra-urban", unit(fe.get("ExtraUrbanMpg"), "mpg")), ("Combined", unit(fe.get("CombinedMpg"), "mpg")), ("Fuel tank", unit(body.get("FuelTankCapacityLitres"), "L")), ("CO₂ (manufacturer)", unit(emi.get("ManufacturerCo2"), "g/km")), ("Euro status", f'Euro {emi.get("EuroStatus")}' if emi.get("EuroStatus") else None)])}</div>
<div class="blk"><h3>Dimensions &amp; weights</h3>{kv([("L × W × H", f'{dim.get("LengthMm")} × {dim.get("WidthMm")} × {dim.get("HeightMm")} mm' if dim.get("LengthMm") else None), ("Wheelbase", unit(dim.get("WheelbaseLengthMm"), "mm")), ("Doors / seats", f'{body.get("NumberOfDoors")} / {body.get("NumberOfSeats")}' if body.get("NumberOfDoors") else None), ("Kerb weight", unit(wt.get("KerbWeightKg"), "kg")), ("Gross vehicle weight", unit(wt.get("GrossVehicleWeightKg"), "kg")), ("Max towing (braked / unbraked)", f'{dvt.get("MaxPermissibleBrakedTrailerMassKg")} / {dvt.get("MaxPermissibleUnbrakedTrailerMassKg")} kg' if dvt.get("MaxPermissibleBrakedTrailerMassKg") else None)])}</div>
<div class="blk"><h3>Safety (Euro NCAP)</h3>{kv([("Overall", ("★" * int(ncap["NcapStarRating"]) + f' ({ncap["NcapStarRating"]} stars)') if ncap.get("NcapStarRating") else None), ("Adult occupant", unit(ncap.get("NcapAdultPercent"), "%")), ("Child occupant", unit(ncap.get("NcapChildPercent"), "%")), ("Pedestrian", unit(ncap.get("NcapPedestrianPercent"), "%")), ("Safety assist", unit(ncap.get("NcapSafetyAssistPercent"), "%"))])}
{('<h3>Battery (starter)</h3><table class="data"><tr><th>Code</th><th>Start/stop</th><th>Years</th></tr>' + batt_rows + '</table>') if batt_rows else ""}</div>
</div>
{('<h2>Wheels &amp; tyres</h2><div class="grid2">' + tyre_html + '</div>') if tyre_html else ""}

<h2>Valuation</h2>{('<div class="grid2"><table class="val">' + val_rows + '</table><div>' + kv([("Valued at", fdate(val["at"])), ("Mileage used", f'{val["mileage"]:,} mi (estimated)' if val["mileage"] else None), ("Book", val["book"]), ("Description", val["description"])]) + '<p class="note">Guide prices assume average condition for the age and mileage.</p></div></div>') if val_rows else '<p class="muted">Not available.</p>'}

{('<h2>Factory equipment (standard fit)</h2><div class="eq">' + equip + '</div><p class="note">The standard specification for this model, not options confirmed on this car.</p>') if equip else ""}

<div class="foot">Data © Vehicle Data Global / DVLA / DVSA, fetched {e(r["meta"]["fetched_at"])}{f' (lookup cost £{r["meta"]["lookup_cost_gbp"]:.2f})' if r["meta"]["lookup_cost_gbp"] else ""}. AI sections are labelled and are not part of the lookup.</div>
</div></body></html>"""
    return page


def to_pdf(page):
    if GOTENBERG_URL:
        boundary = uuid.uuid4().hex
        parts = []
        def field(name, value):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        for k, v in {"paperWidth": "8.27", "paperHeight": "11.69", "marginTop": "0", "marginBottom": "0", "marginLeft": "0",
                     "marginRight": "0", "preferCssPageSize": "true", "printBackground": "true"}.items():
            field(k, v)
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="index.html"\r\nContent-Type: text/html\r\n\r\n'.encode()
                     + page.encode() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"{GOTENBERG_URL}/forms/chromium/convert/html", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.read()
    if CHROME_PATH:
        with tempfile.TemporaryDirectory() as d:
            src, out = os.path.join(d, "r.html"), os.path.join(d, "r.pdf")
            with open(src, "w") as f:
                f.write(page)
            subprocess.run([CHROME_PATH, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={out}", f"file://{src}"],
                           capture_output=True, timeout=90)
            with open(out, "rb") as f:
                return f.read()
    raise RuntimeError("no PDF renderer configured")


# ───────────────────────────── HTTP ─────────────────────────────

INDEX = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vehicle check</title><style>
:root{--bg:#fff;--fg:#1c1f24;--mut:#6b7280}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--fg:#e8eaed;--mut:#9aa0a8}}
body{font-family:-apple-system,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--fg);margin:0;padding:24px 16px;min-height:80vh;display:flex;align-items:center;justify-content:center}
form{width:100%;max-width:380px;display:flex;flex-direction:column;gap:12px}
input{box-sizing:border-box;width:100%;background:#f7d117;color:#1c1f24;border:3px solid #1c1f24;border-radius:8px;font:900 34px/1 "Arial Black",Arial,sans-serif;letter-spacing:.08em;text-transform:uppercase;text-align:center;padding:12px 8px}
button{font-size:17px;font-weight:600;padding:14px;border-radius:8px;border:0;background:var(--fg);color:var(--bg)}
p{margin:0;font-size:13px;color:var(--mut);text-align:center}
</style></head><body><form action="/report" method="get">
<input name="reg" aria-label="Registration" placeholder="AB12 CDE" autocomplete="off" autocapitalize="characters" required>
<button>Get PDF report</button>
<p>A new reg takes about a minute. Cars checked in the last 7 days load instantly.</p>
</form></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "vehicle-check/1"

    def log_message(self, fmt, *args):  # never log headers or query strings
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, indent=2, default=str)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        # JSON API only: Bearer header with the cliproxy key (or API_TOKENS if set).
        h = self.headers.get("Authorization", "")
        tok = h[7:].strip() if h.lower().startswith("bearer ") else ""
        valid = API_TOKENS or ([LLM_API_KEY] if LLM_API_KEY else [])
        return bool(tok) and any(hmac.compare_digest(tok.encode(), t.encode()) for t in valid)

    def report(self, vrm, refresh=False, want_ai=True):
        with vrm_lock(vrm):
            data = lookup(vrm, refresh)
            report = build_report(data)
            ai = data.get("ai")
            if want_ai and (not ai or ai.get("error") or (refresh and not data["_cache"]["hit"])):
                ai = ai_analyse(report)
                if not ai.get("error"):
                    data["ai"] = ai
                    save_ai(data["_id"], ai)
        return data, report, (ai if want_ai else None)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(u.query)
        t0 = time.time()
        if u.path == "/healthz":
            return self.send(200, {"ok": True})
        if u.path == "/":
            return self.send(200, INDEX, "text/html; charset=utf-8")
        if u.path == "/v1/vehicles":
            if not self.authed():
                return self.send(401, {"error": "unauthorised: send Authorization: Bearer <cliproxy key>"}, extra={"WWW-Authenticate": "Bearer"})
            return self.send(200, list_vehicles())
        web = u.path == "/report"
        mm = None if web else re.fullmatch(r"/v1/check/([^/]+)", u.path)
        if not web and not mm:
            return self.send(404, {"error": "not found"})
        raw_vrm = (qs.get("reg") or [""])[0] if web else urllib.parse.unquote(mm.group(1))
        vrm = re.sub(r"\s+", "", raw_vrm).upper()
        if not VRM_RE.match(vrm):
            return self.send(400, {"error": "invalid registration"})
        if not web and not self.authed():
            return self.send(401, {"error": "unauthorised: send Authorization: Bearer <cliproxy key>"}, extra={"WWW-Authenticate": "Bearer"})
        try:
            if web:  # website: reg in, PDF out; never forces a paid refresh
                data, report, ai = self.report(vrm)
                pdf = to_pdf(render_html(report, data, ai))
                log(f"web {vrm} cache={'hit' if data['_cache']['hit'] else 'miss'} {time.time()-t0:.1f}s")
                return self.send(200, pdf, "application/pdf", {"Content-Disposition": f'inline; filename="{vrm}-vehicle-report.pdf"'})
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true")
            want_ai = (qs.get("ai") or ["1"])[0] not in ("0", "false")
            data, report, ai = self.report(vrm, refresh, want_ai)
            log(f"api {vrm} cache={'hit' if data['_cache']['hit'] else 'miss'} {time.time()-t0:.1f}s")
            out = dict(report)
            out["ai"] = ai
            if (qs.get("raw") or ["0"])[0] == "1":
                out["raw"] = data["payloads"]
            return self.send(200, out)
        except LookupError_ as ex:
            return self.send(ex.status, {"error": str(ex)})
        except Exception as ex:
            log(f"error {vrm}: {type(ex).__name__}: {ex}\n{traceback.format_exc()}")
            return self.send(500, {"error": f"internal error: {type(ex).__name__}"})


def main():
    init_db()
    threading.Thread(target=snapshot_loop, daemon=True).start()
    log(f"vehicle-check listening on :{PORT} model={LLM_MODEL} pdf={'gotenberg' if GOTENBERG_URL else 'chrome' if CHROME_PATH else 'none'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
