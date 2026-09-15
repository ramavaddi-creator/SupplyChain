"""
USD/INR reference rate connector -- RBI stopped computing this directly in
2018; Financial Benchmarks India (FBIL) took over. FBIL's own site
(fbil.org.in) is JS-rendered and its real data endpoint couldn't be found
directly. Instead, this uses Frankfurter (frankfurter.dev), a real,
free, no-key, open-source currency API that explicitly lists FBIL as a
registered data provider for INR (confirmed directly this session:
api.frankfurter.dev/v2/rate/USD/INR?providers=FBIL returned a real,
current rate). This is the FBIL rate, sourced through a clean intermediary,
not a different/lower-quality source.
"""
import requests
from .base import BaseConnector


class FBILReferenceRateConnector(BaseConnector):
    source_name = "RBI/FBIL Reference Rate"
    source_type = "government"
    quality_grade_default = "A"

    # Confirmed via Frankfurter's own v2.0.0-beta.1 release notes: the v2
    # API returns a flat array of {date, base, quote, rate} objects (not
    # the nested {"rates": {date: {currency: value}}} shape assumed in an
    # earlier draft of this connector), and the query param is 'quotes',
    # not 'symbols' -- that rename is v2-specific and easy to get wrong if
    # working from v1 examples found elsewhere.
    API_URL = "https://api.frankfurter.dev/v2/rates"

    def fetch(self, **kwargs):
        from datetime import date, timedelta
        end = date.today()
        start = end - timedelta(days=400)
        try:
            resp = requests.get(
                self.API_URL,
                params={"from": start.isoformat(), "to": end.isoformat(),
                        "base": "usd", "quotes": "inr", "providers": "fbil"},
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json()
            print(f"FBIL: fetched {len(data)} daily rates")
            return data
        except requests.exceptions.Timeout:
            print("FBIL: request timed out after 20s")
            return None
        except requests.exceptions.ConnectionError as e:
            print(f"FBIL: connection failed -- {e}")
            return None
        except requests.exceptions.HTTPError as e:
            print(f"FBIL: HTTP error -- {e}")
            return None
        except Exception as e:
            print(f"FBIL: unexpected error -- {type(e).__name__}: {e}")
            return None

    def parse(self, raw):
        """raw is a flat list of {date, base, quote, rate} dicts -- confirmed
        via Frankfurter's own v2 release notes, not the nested shape an
        earlier draft assumed."""
        if raw is None or not isinstance(raw, list):
            return []
        rows = []
        for entry in raw:
            if isinstance(entry, dict) and entry.get("quote") == "INR" and "rate" in entry and "date" in entry:
                rows.append({"date": entry["date"], "value": entry["rate"]})
        return rows

    def normalize(self, parsed_rows):
        out = []
        for r in parsed_rows:
            try:
                value = float(r["value"])
            except (TypeError, ValueError):
                continue
            out.append({"date": r["date"], "value": value})
        return out

    def validate(self, rows):
        good, rejected = [], 0
        for r in rows:
            if r.get("date") and isinstance(r.get("value"), (int, float)) and r["value"] > 0:
                good.append(r)
            else:
                rejected += 1
        return good, rejected

    def save(self, rows):
        cur = self.conn.cursor()
        source_id = self.get_source_id()
        inserted = 0
        for r in rows:
            cur.execute(
                """INSERT INTO external_drivers (driver_type, scope, observation_date, value, unit, source_id, data_quality_score)
                   VALUES ('usd_inr_reference_rate', 'national', ?, ?, 'INR per USD', ?, ?)
                   ON CONFLICT (driver_type, scope, observation_date) DO NOTHING""",
                (r["date"], r["value"], source_id, self.quality_grade_default),
            )
            inserted += cur.rowcount
        self.conn.commit()
        return {"inserted": inserted, "already_present": len(rows) - inserted, "mapping_failed": 0}
