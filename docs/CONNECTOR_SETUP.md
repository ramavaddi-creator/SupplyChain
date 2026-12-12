# Price Intel connector: owner setup (Samahara)

The connector lets Claude (the app on your phone, or the Samahara bar) **read** Price Intel: which items are tracked,
how one item's wholesale and retail prices moved in a city, and the biggest recent moves. It **never changes anything**
in the database. Every answer says whether its prices are **real**, **mixed**, **synthetic** (sample data, not real
prices) or **insufficient evidence**.

It is **off** until you switch it on. With it off, `/mcp` answers "Not Found", exactly as before.

## 1. Switch it on (Render)

Render dashboard → **india-household-price-intelligence** → **Environment** → add:

| Key | Value | Why |
|---|---|---|
| `MCP_CONNECTOR` | `on` | Turns the connector on. Set it to `off` (or delete it) to turn it off again. |
| `MCP_TOKEN` | a long random password you make up (optional) | If set, only callers that send it can read. Leave it out to keep the price data open to read, like the website. |

Save; Render redeploys by itself. Nothing else changes.

## 2. Add it in Claude

claude.ai → **Settings → Connectors → Add custom connector**

- Name: `Price Intel` (exactly this name: the Samahara bar looks for it)
- URL: `https://<your-render-address>/mcp`
- If you set `MCP_TOKEN`: add it as the connector's bearer token / API key, if your Claude plan's connector form offers
  that field. If it does not, leave `MCP_TOKEN` unset: the data is read-only and already public on the website.

Test it: *"Using Price Intel, which items do you track?"* Then: *"How did tomato prices move in Hyderabad over 30 days?"*

## What it can do

| Tool | Gives | Never |
|---|---|---|
| `list_items` | Items tracked, their cities, the latest date, and an evidence label for each | Changes anything |
| `price_trend` | For one item in one city (Hyderabad if none given), 7 to 365 days: wholesale (mandi) and retail prices by date, with first, latest, change %, minimum and maximum computed from the stored data | Estimates or invents a number |
| `latest_alerts` | The largest retail price changes over about 7 days. This app keeps no alert records, so the moves are computed from stored prices, and the answer says so | Predicts anything |

Limits: 60 requests a minute per caller; at most 60 items, 120 points in a series and 20 moves per answer.

## Real or synthetic today

The database is filled with **synthetic sample data** until the real connectors (AGMARKNET, Consumer Affairs, CPI,
WPI) are run with their keys. Rows graded `E` are synthetic, the same rule the website uses, so answers will say
"synthetic sample data, not real prices" until real data arrives.
