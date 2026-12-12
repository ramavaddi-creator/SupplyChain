"""
Price Intel connector for Samahara (owner-approved 12 Dec 2026): a READ-ONLY remote MCP endpoint at POST /mcp.

OFF unless the environment variable MCP_CONNECTOR is "on". When off, /mcp answers 404 exactly as before this file existed.
Optional shared secret: if MCP_TOKEN is set, every request needs `Authorization: Bearer <MCP_TOKEN>`.
Nothing here writes to the database. Every answer carries its evidence label (real / mixed / synthetic / insufficient
evidence), using the same rule as the rest of the app: an observation graded 'E' is synthetic seed data.

Protocol: streamable HTTP, JSON responses (JSON-RPC 2.0): initialize, ping, tools/list, tools/call; notifications get
202; batches are refused; anything else is "method not found" (-32601).

Tools (names are fixed; the Samahara bar calls them):
  list_items     the commodities tracked, with the cities that have data and the latest date
  price_trend    one commodity in one city: wholesale (mandi) and retail series, with a summary computed from the data
  latest_alerts  the largest 7-day moves in retail prices (this app has no alert records, so they are computed)
"""
import hmac
import json
import os
import threading
import time
from collections import defaultdict, deque
from datetime import date, timedelta

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

import database

router = APIRouter()

PROTOCOL = "2025-06-18"
SYNTHETIC_TEXT = "synthetic sample data, not real prices"
DEFAULT_CITY = "Hyderabad"
MAX_ITEMS = 60
MAX_POINTS = 120
MAX_ALERTS = 20
MAX_RESULT_BYTES = 200_000
RATE_PER_MINUTE = 60


def _conn():
    """Patched in tests; uses the app's own connection (SQLite locally, Postgres on Render)."""
    return database.get_conn()


# ------------------------------------------------------------------ switches, auth, rate limit

def enabled() -> bool:
    return os.environ.get("MCP_CONNECTOR", "").strip().lower() == "on"


def _authorized(request: Request) -> bool:
    token = os.environ.get("MCP_TOKEN", "")
    if not token:
        return True
    header = request.headers.get("authorization", "")
    given = header[7:] if header.lower().startswith("bearer ") else ""
    return hmac.compare_digest(given.encode(), token.encode())


_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def _rate_ok(ip: str) -> bool:
    now = time.monotonic()
    with _hits_lock:
        q = _hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= RATE_PER_MINUTE:
            return False
        q.append(now)
        return True


# ------------------------------------------------------------------ evidence

def _evidence(total: int, real: int) -> str:
    """Same thresholds as app._classify_evidence, lower-case for the tools."""
    if total < 5:
        return "insufficient_evidence"
    pct = 100 * real / total
    return "real" if pct >= 80 else "mixed" if pct >= 20 else "synthetic"


def _evidence_note(label: str) -> str:
    return {
        "real": "Real observations from the listed sources.",
        "mixed": "A mix of real observations and synthetic sample data: treat with care.",
        "synthetic": f"This is {SYNTHETIC_TEXT}.",
        "insufficient_evidence": "Too few observations to say anything reliable: unknown.",
    }[label]


def _point_label(n_obs: int, n_real: int) -> str:
    if n_real == 0:
        return "synthetic"
    return "real" if n_real == n_obs else "mixed"


# ------------------------------------------------------------------ tools

def _find_product(cur, item: str):
    q = (item or "").strip()
    if not q:
        raise ValueError("Say which item, for example: tomato.")
    cur.execute("SELECT id, commodity, category, standard_unit FROM product_master WHERE active_status=1 AND LOWER(commodity)=LOWER(?)", (q,))
    rows = cur.fetchall()
    if not rows:
        cur.execute("SELECT id, commodity, category, standard_unit FROM product_master WHERE active_status=1 AND LOWER(commodity) LIKE LOWER(?) ORDER BY commodity", (f"%{q}%",))
        rows = cur.fetchall()
    if not rows:
        return None, []
    if len(rows) > 1:
        return None, [r["commodity"] for r in rows][:20]
    return dict(rows[0]), []


def list_items(query: str = ""):
    conn = _conn()
    try:
        cur = conn.cursor()
        q = (query or "").strip()
        sql = """SELECT p.id, p.commodity, p.category, p.standard_unit, l.city,
                        MAX(o.observation_date) AS latest, COUNT(*) AS n,
                        SUM(CASE WHEN o.data_quality_score = 'E' THEN 0 ELSE 1 END) AS n_real
                 FROM price_observations o
                 JOIN product_master p ON p.id = o.product_id
                 JOIN locations l ON l.id = o.location_id
                 WHERE p.active_status = 1"""
        params = []
        if q:
            sql += " AND (LOWER(p.commodity) LIKE LOWER(?) OR LOWER(p.category) LIKE LOWER(?))"
            params += [f"%{q}%", f"%{q}%"]
        sql += " GROUP BY p.id, p.commodity, p.category, p.standard_unit, l.city ORDER BY p.category, p.commodity, l.city"
        cur.execute(sql, tuple(params))
        items = {}
        for r in cur.fetchall():
            it = items.setdefault(r["id"], {"item": r["commodity"], "category": r["category"], "unit": f"₹ per {r['standard_unit'] or 'unit'}",
                                            "cities": [], "latest_date": None, "_n": 0, "_real": 0})
            it["cities"].append(r["city"])
            it["latest_date"] = max(filter(None, [it["latest_date"], r["latest"]]), default=None)
            it["_n"] += int(r["n"] or 0)
            it["_real"] += int(r["n_real"] or 0)
        out = []
        for it in list(items.values())[:MAX_ITEMS]:
            label = _evidence(it.pop("_n"), it.pop("_real"))
            out.append({**it, "evidence": label})
        labels = {i["evidence"] for i in out}
        return {
            "items": out, "count": len(out), "more_items_not_shown": max(0, len(items) - MAX_ITEMS),
            "evidence": labels.pop() if len(labels) == 1 else ("mixed" if labels else "insufficient_evidence"),
            "evidence_note": (f"Every item listed here is {SYNTHETIC_TEXT}." if out and all(i["evidence"] == "synthetic" for i in out)
                              else "Each item carries its own evidence label." if out else "No items match: unknown."),
        }
    finally:
        conn.close()


def price_trend(item: str, city: str = "", days: int = 30):
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise ValueError("days must be a whole number from 7 to 365.")
    if not 7 <= days <= 365:
        raise ValueError("days must be from 7 to 365.")
    conn = _conn()
    try:
        cur = conn.cursor()
        product, choices = _find_product(cur, item)
        if not product:
            if choices:
                return {"item": item, "found": False, "did_you_mean": choices, "note": "More than one item matches. Ask again with the exact name."}
            return {"item": item, "found": False, "note": "This item is not tracked: unknown."}
        city_note = None
        c = (city or "").strip()
        if not c:
            c, city_note = DEFAULT_CITY, f"No city given, so {DEFAULT_CITY} is shown."
        cur.execute("SELECT id, city FROM locations WHERE LOWER(city)=LOWER(?)", (c,))
        loc = cur.fetchone()
        if not loc:
            cur.execute("SELECT city FROM locations ORDER BY city")
            return {"item": product["commodity"], "city": c, "found": False, "known_cities": [r["city"] for r in cur.fetchall()],
                    "note": "This city is not tracked: unknown."}
        cur.execute("""SELECT MAX(observation_date) AS d FROM price_observations
                       WHERE product_id=? AND location_id=? AND channel IN ('mandi','local_retail')""", (product["id"], loc["id"]))
        last = (cur.fetchone() or {"d": None})["d"]
        if not last:
            return {"item": product["commodity"], "city": loc["city"], "found": False, "note": "No prices are stored for this item in this city: unknown."}
        start = (date.fromisoformat(last) - timedelta(days=days)).isoformat()
        cur.execute(
            """SELECT o.observation_date AS d, o.channel AS ch, o.normalized_unit_price AS price,
                      o.data_quality_score AS q, s.source_name AS src
               FROM price_observations o JOIN data_sources s ON s.id = o.source_id
               WHERE o.product_id=? AND o.location_id=? AND o.channel IN ('mandi','local_retail')
                 AND (o.grade='FAQ' OR o.grade IS NULL) AND o.observation_date > ? AND o.observation_date <= ?
               ORDER BY o.observation_date""",
            (product["id"], loc["id"], start, last),
        )
        by_date = {}
        total = real = 0
        for r in cur.fetchall():
            p = by_date.setdefault(r["d"], {"mandi": [], "local_retail": [], "n": 0, "real": 0, "sources": set()})
            p[r["ch"]].append(float(r["price"]))
            p["n"] += 1
            p["sources"].add(r["src"])
            is_real = r["q"] != "E"
            p["real"] += int(is_real)
            total += 1
            real += int(is_real)
        unit = f"₹ per {product['standard_unit'] or 'unit'}"
        points = []
        for d in sorted(by_date):
            p = by_date[d]
            avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
            points.append({"date": d, "wholesale_price": avg(p["mandi"]), "retail_price": avg(p["local_retail"]), "unit": unit,
                           "evidence": _point_label(p["n"], p["real"]), "sources": sorted(p["sources"])})
        sampling = "every day with data"
        if len(points) > MAX_POINTS:
            step = -(-len(points) // MAX_POINTS)
            points = points[::-1][::step][::-1]
            sampling = f"every {step}th day with data (the full series is longer than {MAX_POINTS} points)"

        def summary(key):
            vals = [(pt["date"], pt[key]) for pt in points if pt[key] is not None]
            if len(vals) < 2:
                return {"note": "Not enough data: unknown."}
            first, latest = vals[0][1], vals[-1][1]
            return {"first": {"date": vals[0][0], "price": first}, "latest": {"date": vals[-1][0], "price": latest},
                    "change_pct": round(100 * (latest - first) / first, 1) if first else None,
                    "min": min(v for _, v in vals), "max": max(v for _, v in vals)}

        label = _evidence(total, real)
        return {
            "item": product["commodity"], "category": product["category"], "city": loc["city"], "city_note": city_note,
            "days": days, "from": start, "to": last, "unit": unit, "sampling": sampling,
            "evidence": label, "evidence_note": _evidence_note(label), "observations": total,
            "summary": {"wholesale": summary("wholesale_price"), "retail": summary("retail_price"),
                        "method": "Computed from the stored observations in this window; nothing is estimated."},
            "series": points,
        }
    finally:
        conn.close()


def latest_alerts(city: str = "", limit: int = 10):
    try:
        limit = max(1, min(MAX_ALERTS, int(limit)))
    except (TypeError, ValueError):
        raise ValueError("limit must be a whole number up to 20.")
    conn = _conn()
    try:
        cur = conn.cursor()
        params = []
        where = "o.channel='local_retail' AND (o.grade='FAQ' OR o.grade IS NULL)"
        c = (city or "").strip()
        if c:
            cur.execute("SELECT id, city FROM locations WHERE LOWER(city)=LOWER(?)", (c,))
            loc = cur.fetchone()
            if not loc:
                return {"city": c, "alerts": [], "note": "This city is not tracked: unknown."}
            where += " AND o.location_id=?"
            params.append(loc["id"])
        cur.execute(f"SELECT MAX(o.observation_date) AS d FROM price_observations o WHERE {where}", tuple(params))
        last = (cur.fetchone() or {"d": None})["d"]
        if not last:
            return {"city": c or "all", "alerts": [], "note": "No retail prices are stored: unknown."}
        start = (date.fromisoformat(last) - timedelta(days=14)).isoformat()
        cur.execute(
            f"""SELECT p.commodity AS item, p.standard_unit AS u, l.city AS city, o.observation_date AS d,
                       AVG(o.normalized_unit_price) AS price, COUNT(*) AS n,
                       SUM(CASE WHEN o.data_quality_score = 'E' THEN 0 ELSE 1 END) AS n_real
                FROM price_observations o JOIN product_master p ON p.id = o.product_id JOIN locations l ON l.id = o.location_id
                WHERE {where} AND o.observation_date > ?
                GROUP BY p.commodity, p.standard_unit, l.city, o.observation_date""",
            (*params, start),
        )
        series = defaultdict(list)
        for r in cur.fetchall():
            series[(r["item"], r["u"], r["city"])].append((r["d"], float(r["price"]), int(r["n"]), int(r["n_real"] or 0)))
        moves = []
        for (item, unit, cty), rows in series.items():
            rows.sort()
            end_d, end_p = rows[-1][0], rows[-1][1]
            target = (date.fromisoformat(end_d) - timedelta(days=7)).isoformat()
            before = [r for r in rows if r[0] <= target]
            if not before or not before[-1][1]:
                continue
            b = before[-1]
            n = sum(r[2] for r in rows if r[0] >= b[0])
            nr = sum(r[3] for r in rows if r[0] >= b[0])
            label = _evidence(n, nr)
            moves.append({"item": item, "city": cty, "from": {"date": b[0], "price": round(b[1], 2)}, "to": {"date": end_d, "price": round(end_p, 2)},
                          "change_pct": round(100 * (end_p - b[1]) / b[1], 1), "unit": f"₹ per {unit or 'unit'}", "evidence": label,
                          "evidence_note": _evidence_note(label)})
        moves.sort(key=lambda m: abs(m["change_pct"]), reverse=True)
        top = moves[:limit]
        labels = {m["evidence"] for m in top}
        return {
            "city": c or "all", "as_of": last, "alerts": top,
            "method": ("This app has no stored alert records. These are the largest changes in local retail price between the latest date "
                       "and about 7 days earlier, computed from the stored observations. Nothing is predicted."),
            "evidence": labels.pop() if len(labels) == 1 else ("mixed" if labels else "insufficient_evidence"),
            "evidence_note": (f"All of these are {SYNTHETIC_TEXT}." if top and all(m["evidence"] == "synthetic" for m in top)
                              else "Each move carries its own evidence label." if top else "No moves could be computed: unknown."),
        }
    finally:
        conn.close()


RO = {"readOnlyHint": True, "openWorldHint": False}
TOOLS = [
    {"name": "list_items", "description": "The household commodities Price Intel tracks, with the cities that have prices and the latest date. Every item carries an evidence label: real, mixed, synthetic (sample data, not real prices) or insufficient_evidence.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {"query": {"type": "string", "maxLength": 80, "description": "Optional words to filter by item or category, e.g. tomato or pulses"}}},
     "annotations": {"title": "Items tracked", **RO}},
    {"name": "price_trend", "description": "Wholesale (mandi) and retail prices for one item in one city over the last N days of stored data, with a summary (first, latest, change %, min, max) computed from the data. Always read the evidence label back: synthetic means sample data, not real prices.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["item"], "properties": {
         "item": {"type": "string", "maxLength": 80, "description": "Item name from list_items, e.g. Tomato"},
         "city": {"type": "string", "maxLength": 60, "description": "City, e.g. Hyderabad (default)"},
         "days": {"type": "integer", "minimum": 7, "maximum": 365, "description": "Window in days, default 30"}}},
     "annotations": {"title": "Price trend", **RO}},
    {"name": "latest_alerts", "description": "The biggest recent moves in retail prices: the largest % change over about 7 days, computed from stored data (this app keeps no alert records). Each move carries an evidence label.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "city": {"type": "string", "maxLength": 60, "description": "Optional city; all cities if left out"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "How many moves, default 10"}}},
     "annotations": {"title": "Biggest recent moves", **RO}},
]
_IMPL = {"list_items": lambda a: list_items(a.get("query", "")),
         "price_trend": lambda a: price_trend(a.get("item", ""), a.get("city", ""), a.get("days", 30)),
         "latest_alerts": lambda a: latest_alerts(a.get("city", ""), a.get("limit", 10))}


def call_tool(name: str, args):
    fn = _IMPL.get(name)
    if not fn:
        raise LookupError(f"Unknown tool: {name}")
    out = fn(args if isinstance(args, dict) else {})
    text = json.dumps(out, ensure_ascii=False)
    if len(text.encode()) > MAX_RESULT_BYTES:
        if isinstance(out.get("series"), list):
            while len(json.dumps(out, ensure_ascii=False).encode()) > MAX_RESULT_BYTES and len(out["series"]) > 10:
                out["series"] = out["series"][::2]
            out["sampling"] = "thinned to fit the size limit"
        else:
            out = {"note": "The answer was too large; ask for less.", "evidence": out.get("evidence", "unknown")}
    return out


# ------------------------------------------------------------------ JSON-RPC over HTTP

def _rpc(id_, result):
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": result})


def _err(id_, code, message, status=200):
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}, status_code=status)


def handle_message(msg):
    """Answer one JSON-RPC message. Returns a Response."""
    if isinstance(msg, list):
        return _err(None, -32600, "Batches are not supported", 400)
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request", 400)
    id_, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if id_ is None:
        return Response(status_code=202)  # a notification: nothing to answer
    if method == "initialize":
        pv = params.get("protocolVersion") if isinstance(params, dict) else None
        return _rpc(id_, {"protocolVersion": pv if isinstance(pv, str) else PROTOCOL,
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "Price Intel", "version": "1.0.0"},
                          "instructions": ("India Household Price Intelligence, read only. Call list_items first. Every answer has an evidence "
                                           "label: always say it. 'synthetic' means sample data, not real prices. If something is not stored, "
                                           "say unknown.")})
    if method == "ping":
        return _rpc(id_, {})
    if method == "tools/list":
        return _rpc(id_, {"tools": TOOLS})
    if method == "tools/call":
        name = str((params or {}).get("name", ""))
        try:
            out = call_tool(name, (params or {}).get("arguments"))
            return _rpc(id_, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "structuredContent": out, "isError": False})
        except (ValueError, LookupError) as e:
            return _rpc(id_, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception:
            return _rpc(id_, {"content": [{"type": "text", "text": "Price Intel could not answer this right now."}], "isError": True})
    return _err(id_, -32601, f"Method not found: {method}")


@router.api_route("/mcp", methods=["GET", "POST", "DELETE"])
async def mcp_endpoint(request: Request):
    if not enabled():
        raise HTTPException(404, "Not Found")  # exactly what /mcp answered before this connector existed
    if not _authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": 'Bearer realm="Price Intel"'})
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
    if not _rate_ok(ip):
        return JSONResponse({"error": "too many requests; try again in a minute"}, status_code=429, headers={"Retry-After": "60"})
    raw = await request.body()
    if len(raw) > 64_000:
        return _err(None, -32600, "Request too large", 413)
    try:
        msg = json.loads(raw or b"null")
    except ValueError:
        return _err(None, -32700, "Parse error", 400)
    return handle_message(msg)
