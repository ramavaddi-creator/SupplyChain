"""
AGMARKNET connector -- mandi / agricultural wholesale market prices.

Real endpoint: data.gov.in's AGMARKNET "Variety-wise Daily Market Prices" API
(resource id 9ef84268-d588-465a-a308-a864a43d0070).

Requires an API key (free, from https://data.gov.in -> My Account -> API Key)
set as the AGMARKNET_API_KEY environment variable.
"""
import os
import time
import requests
from datetime import datetime
from .base import BaseConnector

API_URL = "https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070"


class AGMARKNETConnector(BaseConnector):
    source_name = "AGMARKNET"
    source_type = "government"
    quality_grade_default = "A"

    def fetch(self, state=None, commodity=None, limit=500):
        """
        Timeout/retry values based on real evidence: a production MCP
        server built for this exact resource ID defaults to a 30s timeout
        with 3 retries (github.com/Yash-Kavaiya/data-gov-in-mcp).

        CRITICAL: api.data.gov.in silently hangs (never responds -- looks
        exactly like a network timeout) when it sees Python's default
        User-Agent header. Confirmed directly this session: curl worked
        instantly with real data on the identical URL/params, plain Python
        requests() timed out every single time, and the fix was exactly
        this one header. Without this, the connector looks permanently
        broken even with a perfectly valid key and a fine network
        connection -- this was the actual root cause of AGMARKNET
        appearing to not work from this machine tonight.
        """
        api_key = os.environ.get("AGMARKNET_API_KEY")
        if not api_key:
            print("AGMARKNET: no API key set (AGMARKNET_API_KEY env var missing)")
            return None
        params = {
            "api-key": api_key,
            "format": "json",
            "limit": limit,
        }
        if state:
            params["filters[state]"] = state
        if commodity:
            params["filters[commodity]"] = commodity

        headers = {"User-Agent": "curl/8.4.0"}

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                resp = requests.get(API_URL, params=params, headers=headers, timeout=30)
                resp.raise_for_status()
                records = resp.json().get("records", [])
                print(f"AGMARKNET: fetched {len(records)} records successfully (attempt {attempt})")
                return records
            except requests.exceptions.HTTPError as e:
                print(f"AGMARKNET: HTTP error {e.response.status_code if e.response else '?'} -- {e}")
                return None
            except requests.exceptions.ConnectionError as e:
                print(f"AGMARKNET: connection failed on attempt {attempt}/{max_retries} -- {e}")
            except requests.exceptions.Timeout:
                print(f"AGMARKNET: timed out after 30s on attempt {attempt}/{max_retries}")
            except Exception as e:
                print(f"AGMARKNET: unexpected error -- {type(e).__name__}: {e}")
                return None
            if attempt < max_retries:
                time.sleep(1)
        print(f"AGMARKNET: gave up after {max_retries} attempts")
        return None

    def parse(self, raw):
        rows = []
        for rec in raw:
            rows.append({
                "date": rec.get("arrival_date"),
                "state": rec.get("state"),
                "district": rec.get("district"),
                "market": rec.get("market"),
                "commodity": rec.get("commodity"),
                "variety": rec.get("variety"),
                "grade": rec.get("grade"),
                "arrivals": rec.get("arrivals"),
                "min_price": rec.get("min_price"),
                "max_price": rec.get("max_price"),
                "modal_price": rec.get("modal_price"),
                "original_unit": "quintal",
            })
        return rows

    def normalize(self, parsed_rows):
        out = []
        for r in parsed_rows:
            try:
                modal = float(r["modal_price"])
            except (TypeError, ValueError):
                continue
            r["standard_quantity"] = 1
            r["standard_unit"] = "kg"
            r["normalized_unit_price"] = round(modal / 100.0, 2)
            r["original_price"] = modal
            r["original_quantity"] = 1
            out.append(r)
        return out

    def save(self, rows):
        saved = 0
        for r in rows:
            product_id = self.resolve_product(r.get("commodity"))
            location_id = self.resolve_location(r.get("district") or r.get("market"))
            if not product_id or not location_id or not r.get("date"):
                continue
            self.insert_observation(
                product_id=product_id, location_id=location_id, channel="mandi",
                observation_date=r["date"],
                original_quantity=r.get("original_quantity", 1), original_unit=r.get("original_unit", "quintal"),
                original_price=r.get("original_price"),
                standard_quantity=r.get("standard_quantity", 1), standard_unit=r.get("standard_unit", "kg"),
                normalized_unit_price=r["normalized_unit_price"],
                data_quality_score=self.quality_grade_default,
            )
            saved += 1
        self.conn.commit()
        return saved
