"""
render.py — assembles data/<country>/*.jsonl history into HTML pages via Jinja2.

Two kinds of output, per country:
  - index.html: the full combined dashboard (all panels on one page).
  - panel-*.html: one standalone page per individual panel (each index,
    sectors, industries, each breadth metric), for embedding separately
    (e.g. one Notion /embed block per panel instead of one long scrolling
    embed of the whole dashboard). Each panel page only embeds its own
    slice of data, so it stays lightweight even though the combined page
    is large (a full year of sector/industry history for every group).

Both share the same docs/dashboard.css and docs/dashboard.js — dashboard.js
reads data-keys attributes off each panel's container element and only
wires up what's actually present on the page, so one script serves every
page variant.

Country layout: the US renders to docs/ and India to docs/in/. That asymmetry
is deliberate (see config.py) — the US embed URLs are already live in Notion.
India's pages therefore need `asset_prefix` of "../" to reach the shared CSS/JS
at the docs root, while the US pages use "".
"""

import hashlib
import json
import os
from datetime import datetime, timezone

from jinja2 import Environment, FileSystemLoader

import config
import flags
import signal_scan
import store

# Series that exist for every country under the same filename. Index series are
# added per country, since the keys differ (nasdaq/sp500/russell2000 vs
# sensex/nifty500/...).
COMMON_SERIES_FILES = {
    "environment": "environment.jsonl",
    "sector_ranks": "sector_ranks.jsonl",
    "industry_ranks": "industry_ranks.jsonl",
    "breadth_adv_decl": "breadth_adv_decl.jsonl",
    "breadth_new_hilo": "breadth_new_hilo.jsonl",
    # Same file, second view. The net figure answers "which side is winning";
    # it cannot tell 200-vs-190 from 12-vs-2, which are opposite markets with
    # the same net of 10. This key carries the two raw counts so both are
    # readable on their own.
    "breadth_hilo_counts": "breadth_new_hilo.jsonl",
    "breadth_pct_up20": "breadth_pct_up20.jsonl",
    "breadth_pct_up30": "breadth_pct_up30.jsonl",
    "breadth_pct_down20": "breadth_pct_down20.jsonl",
    "breadth_pct_down30": "breadth_pct_down30.jsonl",
}

BREADTH_LABELS = {
    "breadth_adv_decl": "Net Advancers − Decliners",
    "breadth_new_hilo": "Net New Highs − New Lows",
    "breadth_hilo_counts": "52-Week Highs & Lows",
    "breadth_pct_up20": "% Up 20%+ (5D)",
    "breadth_pct_up30": "% Up 30%+ (5D)",
    "breadth_pct_down20": "% Down 20%+ (5D)",
    "breadth_pct_down30": "% Down 30%+ (5D)",
}

_ENV = Environment(loader=FileSystemLoader(os.path.join(config.SRC_DIR, "templates")))


def series_files(country):
    files = dict(COMMON_SERIES_FILES)
    for key in config.COUNTRIES[country]["index_tickers"]:
        files[f"index_{key}"] = f"index_{key}.jsonl"
    return files


def index_labels(country):
    """{series_key: label} — e.g. {"index_sp500": "S&P 500"}."""
    return {
        f"index_{key}": label
        for key, label in config.COUNTRIES[country]["index_labels"].items()
    }


def index_tickers(country):
    """{series_key: raw ticker} — e.g. {"index_sp500": "^GSPC"} — so the card
    can say which underlying symbol it's actually tracking, not just the
    friendly name."""
    return {
        f"index_{key}": symbol
        for key, symbol in config.COUNTRIES[country]["index_tickers"].items()
    }


def load_all_series(country):
    return {
        key: store.read_jsonl(os.path.join(config.data_dir(country), filename))
        for key, filename in series_files(country).items()
    }


# A series smaller than this is cheaper to inline than to fetch — a second
# HTTP round trip costs more than the bytes saved.
INLINE_BYTE_LIMIT = 32 * 1024

# Sessions kept in the tail file the page paints from. One trading year: long
# enough that 1W/1M/3M/6M/YTD are all answered from it with no second request.
TAIL_SESSIONS = 252


def externalize_series(country, payload):
    """Move bulky series out of the HTML into fetched JSON files.

    Inlining put every byte in front of first paint: the browser could not
    show a single number until six years of industry ranks had downloaded and
    parsed, which is what made the Notion embeds feel broken.

    Small series stay inline — a round trip is not worth saving 4KB. Big ones
    are written twice: a tail the page paints from immediately, and the full
    history fetched afterwards, because "Since Inception" is the default
    timeframe and a tail alone would quietly mislabel one year as everything.

    Mutates and returns `payload`.
    """
    series = payload.get("series")
    if not series:
        return payload

    out_dir = os.path.join(config.docs_dir(country), "series")
    os.makedirs(out_dir, exist_ok=True)

    manifest, inline = {}, {}
    for key, rows in series.items():
        blob = json.dumps(rows, separators=(",", ":"))
        if len(blob) <= INLINE_BYTE_LIMIT or len(rows) <= TAIL_SESSIONS:
            inline[key] = rows
            continue

        with open(os.path.join(out_dir, f"{key}.json"), "w",
                  encoding="utf-8") as f:
            f.write(blob)
        tail = rows[-TAIL_SESSIONS:]
        with open(os.path.join(out_dir, f"{key}.tail.json"), "w",
                  encoding="utf-8") as f:
            json.dump(tail, f, separators=(",", ":"))

        manifest[key] = {
            "tail": f"series/{key}.tail.json",
            "full": f"series/{key}.json",
            "rows": len(rows),
            "tailRows": len(tail),
        }

    payload["series"] = inline
    if manifest:
        payload["seriesManifest"] = manifest
    return payload


def asset_version():
    """Fingerprint of the shared CSS/JS, appended to their URLs as ?v=.

    GitHub Pages serves these with a long cache lifetime, so without it a
    browser that has visited before keeps running the JS it already has —
    a deployed fix simply does not arrive. This bit me while verifying the
    composition chart: the file on Pages was correct and the page was
    executing a stale copy. Notion embeds are the same browser, so every
    panel would have had the same problem.

    Content-hashed rather than timestamped, so an unchanged file keeps its
    URL and stays cached.
    """
    h = hashlib.md5()
    for name in ("dashboard.css", "dashboard.js", "tv_embed.js", "std_chart.js"):
        path = os.path.join(config.DOCS_DIR, name)
        if os.path.exists(path):
            with open(path, "rb") as f:
                h.update(f.read())
    return h.hexdigest()[:10]


def asset_prefix(country):
    """Relative path from a country's pages back to the shared docs root, where
    dashboard.css / dashboard.js / vendor/ live."""
    sub = config.COUNTRIES[country]["docs_subdir"]
    return "../" * len(sub.strip("/").split("/")) if sub else ""


def country_links(country, filename):
    """Nav entries pointing at the same panel in each country, so a viewer can
    flip between markets without hunting for the other URL."""
    links = []
    for code, cfg in config.COUNTRIES.items():
        sub = cfg["docs_subdir"]
        if code == country:
            href = filename
        elif sub:
            href = asset_prefix(country) + sub + "/" + filename
        else:
            href = asset_prefix(country) + filename
        links.append({"code": code, "label": cfg["short"], "title": cfg["label"],
                      "flag": flags.flag(code),
                      "href": href, "active": code == country})
    return links


def _load_classification(country):
    path = os.path.join(config.data_dir(country), "classification.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def render_dashboard(country):
    cfg = config.COUNTRIES[country]
    series = load_all_series(country)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

    data_json = json.dumps(externalize_series(country, {
        "generated_at": generated_at,
        "country": country,
        "indexLabels": index_labels(country),
        "indexTickers": index_tickers(country),
        "build": asset_version(),
        "assetPrefix": asset_prefix(country),
        "series": series,
    }), separators=(",", ":"))

    template = _ENV.get_template("dashboard.html.j2")
    html = template.render(
        generated_at=generated_at,
        data_json=data_json,
        country_label=cfg["label"],
        country_flag=flags.flag(country),
        index_keys_csv=",".join(f"index_{k}" for k in cfg["index_tickers"]),
        asset_prefix=asset_prefix(country),
        asset_version=asset_version(),
        country_links=country_links(country, "index.html"),
    )

    out_dir = config.docs_dir(country)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "index.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


def _index_body(key):
    return f'<div class="card-grid" id="indices-grid" data-keys="{key}"></div>'


def _summary_body():
    return '<div id="environment-panel"></div>'


def _replay_body():
    return """
<div id="replay-panel">
  <div class="replay-controls">
    <button class="icon-btn" id="replay-prev" title="Previous session">&lsaquo;</button>
    <input type="date" id="replay-date">
    <button class="icon-btn" id="replay-next" title="Next session">&rsaquo;</button>
    <button class="icon-btn" id="replay-latest">Latest</button>
    <input type="search" id="replay-ticker" placeholder="Ticker, e.g. NVDA" list="replay-tickers" autocomplete="off">
    <datalist id="replay-tickers"></datalist>
    <span id="replay-ticker-result"></span>
  </div>
  <div id="replay-body"></div>
</div>
""".strip()


def _read_accdist(country, name):
    path = os.path.join(config.data_dir(country), name)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _distribution_body():
    return """
<div id="dist-root"></div>
""".strip()


def _stock_body():
    # The suggestion list is built client-side from the classification map the
    # page already carries, rather than emitted here as a few thousand
    # duplicate <option> tags.
    return """
<div id="stock-panel">
  <div class="replay-controls">
    <input type="search" id="stock-ticker" placeholder="Ticker, e.g. SNDK" list="stock-tickers" autocomplete="off">
    <datalist id="stock-tickers"></datalist>
    <button class="icon-btn" id="stock-prev" title="Previous session">&lsaquo;</button>
    <input type="date" id="stock-date">
    <button class="icon-btn" id="stock-next" title="Next session">&rsaquo;</button>
    <button class="icon-btn" id="stock-latest">Latest</button>
    <span id="stock-status"></span>
  </div>
  <div id="stock-body"></div>
</div>
""".strip()


def _compact_groups(rows, items_field, name_field):
    """Rebuilds the per-day group tables as a name list plus numeric arrays.

    The replay page needs every date, and the industry history alone is 3.6MB
    as stored - mostly the same field names and group names repeated 252 times.
    Emitting names once and then [rank, 1d, 5d, 20d] per group per day cuts it
    to a fraction, which matters when the page has to load inside a Notion
    embed."""
    names, index_of = [], {}
    by_date = {}
    for row in rows:
        values = []
        for item in row.get(items_field, []):
            name = item.get(name_field)
            if name is None:
                continue
            if name not in index_of:
                index_of[name] = len(names)
                names.append(name)
            values.append([
                index_of[name],
                item.get("rank"),
                item.get("chg_1d"),
                item.get("chg_5d"),
                item.get("chg_20d"),
            ])
        by_date[row["date"]] = values
    return {"names": names, "byDate": by_date}


def write_replay_files(country, series):
    """One JSON per session under docs/<country>/replay/.

    The replay page used to carry every series inline. At a year that was a few
    megabytes; at six it is roughly eleven, all parsed before first paint, in a
    Notion iframe. Since the page only ever shows ONE date at a time, the data
    is stored the way it is read — one file per session, fetched on demand,
    exactly as the stock page fetches one ticker.

    Returns the list of session dates, which is all the page needs up front.
    """
    out_dir = os.path.join(config.docs_dir(country), "replay")
    os.makedirs(out_dir, exist_ok=True)

    labels = index_labels(country)
    env_by_date = {r["date"]: r for r in series.get("environment", [])}

    def group_by_date(rows, items_field, name_field):
        out = {}
        for row in rows:
            out[row["date"]] = [
                {"name": item.get(name_field), "rank": item.get("rank"),
                 "chg_1d": item.get("chg_1d"), "chg_5d": item.get("chg_5d"),
                 "chg_20d": item.get("chg_20d")}
                for item in row.get(items_field, []) if item.get(name_field)
            ]
        return out

    sectors_by_date = group_by_date(series.get("sector_ranks", []), "sectors", "sector")
    industries_by_date = group_by_date(series.get("industry_ranks", []), "industries", "industry")

    # Index rows carried forward: a session missing from one index's series
    # should still show its last known reading rather than a blank.
    index_rows = {key: sorted(series.get(key, []), key=lambda r: r["date"]) for key in labels}
    index_cursor = {key: 0 for key in labels}
    index_last = {key: None for key in labels}

    dates = sorted(env_by_date)
    for date_str in dates:
        indices_now = {}
        for key in labels:
            rows = index_rows[key]
            while index_cursor[key] < len(rows) and rows[index_cursor[key]]["date"] <= date_str:
                row = rows[index_cursor[key]]
                index_last[key] = {"close": row["close"], "a10": row["above_ema10"],
                                   "a20": row["above_ema20"], "a50": row["above_ema50"]}
                index_cursor[key] += 1
            if index_last[key]:
                indices_now[key] = index_last[key]

        payload = {
            "date": date_str,
            "environment": env_by_date.get(date_str),
            "indices": indices_now,
            "sectors": sectors_by_date.get(date_str, []),
            "industries": industries_by_date.get(date_str, []),
        }
        with open(os.path.join(out_dir, f"{date_str}.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))

    return dates


def build_replay_payload(country, series, generated_at):
    labels = index_labels(country)
    dates = write_replay_files(country, series)
    return {
        "generated_at": generated_at,
        "country": country,
        "indexLabels": labels,
        # Just the session list; everything else arrives per date.
        "replayDates": dates,
        "replayDir": "replay",
        "classification": _load_classification(country),
        "sectorMembers": sector_member_counts(country),
        "tickerDir": config.TICKER_DIR_NAME,
    }


def _tmle_leaders_body():
    # The stock/score panel is the SAME markup as the standalone "Leader
    # Score" page (_tmle_stock_body()) — clicking a row here publishes a
    # ticker over the page's existing Sync bus, and renderTmleStock() is
    # already called unconditionally on every page (guarded by its own
    # "if (!host) return"), so embedding this markup is the entire change:
    # no new JS, no new data plumbing beyond what render_tmle_panels()
    # already computes for the standalone page.
    return """
<div id="tmle-digest"></div>
<div class="tf-toggle" id="tmle-filter">
  <button class="tf-btn active" data-filter="actionable">Buyable now</button>
  <button class="tf-btn" data-filter="broken">Broken ex-leaders</button>
  <button class="tf-btn" data-filter="all">Everything scored</button>
</div>
<div id="tmle-legend" class="tmle-legend"></div>
<div class="table-wrap"><table id="tmle-leaders-table">
  <thead><tr>
    <th data-sort="rank">#</th><th data-sort="ticker">Ticker</th>
    <th data-sort="composite">Score</th>
    <th data-sort="F1">F1</th><th data-sort="F4">F4</th>
    <th data-sort="F4B">F4B</th><th data-sort="F5">F5</th>
    <th data-sort="gain" title="Rise from the low this advance started at">Up from low</th>
    <th data-sort="drawdown" title="How far below the highest close of this advance">Off high</th>
    <th data-sort="episode_days" title="Trading sessions the advance lasted">Sessions</th>
    <th data-sort="stage">Stage</th>
  </tr></thead><tbody></tbody>
</table></div>
<div class="empty-note" style="margin-top:18px">Click a row for that name's score history and full factor breakdown.</div>
""".strip() + "\n" + _tmle_stock_body()


def _tmle_emerging_body():
    return """
<div class="empty-note">Ranked by how much the score has <b>climbed</b>, not by the score itself — leadership forming rather than leadership confirmed. Actionable names only.</div>
<div class="table-wrap"><table id="tmle-emerging-table">
  <thead><tr>
    <th data-sort="ticker">Ticker</th><th data-sort="composite">Score</th>
    <th data-sort="d4" title="Change in the composite score over 4 weeks, in points">4-week change (pts)</th>
    <th data-sort="d12" title="Change in the composite score over 12 weeks, in points">12-week change (pts)</th>
    <th data-sort="gain" title="Rise from the low this advance started at">Up from low</th>
    <th data-sort="drawdown" title="How far below the highest close of this advance">Off high</th>
    <th data-sort="episode_days" title="Trading sessions since this advance began">Sessions in move</th>
  </tr></thead><tbody></tbody>
</table></div>
""".strip()


def _tmle_stock_body():
    return """
<div id="tmle-stock-panel">
  <div class="replay-controls">
    <input type="search" id="tmle-ticker" placeholder="Ticker" list="tmle-tickers" autocomplete="off">
    <datalist id="tmle-tickers"></datalist>
    <span id="tmle-status"></span>
  </div>
  <div id="tmle-stock-body"></div>
</div>
""".strip()


def _compute_price_stage2_signals(country, max_days=14, limit=60, min_adr=1.5):
    """Stage 2 for markets where TMLE does not run (India), from each name's own price file with plain rules.

    A name is in Stage 2 on a day when ALL of these hold: close above its 150-day average (the 30-week line), that
    average higher than it was 20 sessions ago, and the 50-day average above the 150-day. The signal is the day that
    run of 'yes' began, kept while it is at most max_days old and the name was NOT in Stage 2 for the 10 sessions
    before. 'Actionable' means within 25% of its 52-week high and not more than 40% above its 150-day (not yet
    stretched). The same fields as the US list, so the page treats both alike."""
    data_dir_ = config.data_dir(country)
    quotes = {}
    qp = os.path.join(data_dir_, "hilo_quotes.json")
    if os.path.exists(qp):
        with open(qp, encoding="utf-8") as f:
            quotes = json.load(f)
    universe = _load_ticker_universe(country, quotes)
    industry_rows = store.read_jsonl(os.path.join(data_dir_, "industry_ranks.jsonl"))

    def rank_of(day, industry):
        for item in day.get("industries", []):
            if item.get("industry") == industry:
                return item.get("rank")
        return None
    past = industry_rows[max(0, len(industry_rows) - 21)] if industry_rows else None
    now = industry_rows[-1] if industry_rows else None

    def sma(vals, i, w):
        seg = vals[i - w + 1:i + 1]
        return sum(seg) / w if len(seg) == w and None not in seg else None

    tdir = config.ticker_dir(country)
    out = []
    for ticker, (sector, industry, adr, market_cap) in universe.items():
        if adr is not None and adr < min_adr:
            continue
        path = os.path.join(tdir, ticker + ".json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except Exception:
            continue
        c, hi, lo, dates = p.get("close") or [], p.get("high") or [], p.get("low") or [], p.get("dates") or []
        n = len(c) - 1
        if n < 175 or c[n] is None:
            continue
        s50 = [None] * (n + 1)
        s150 = [None] * (n + 1)
        for i in range(max(149, n - 40), n + 1):
            s50[i], s150[i] = sma(c, i, 50), sma(c, i, 150)

        def stage2(i):
            if i < 20 or c[i] is None or s150[i] is None or s50[i] is None:
                return False
            prev = sma(c, i - 20, 150)
            return prev is not None and c[i] > s150[i] and s150[i] > prev and s50[i] > s150[i]
        if not stage2(n):
            continue
        start = n
        while start - 1 >= max(149, n - 40) and stage2(start - 1):
            start -= 1
        if start <= max(149, n - 40):
            continue  # already in Stage 2 for the whole look-back, not a fresh flip
        days = n - start
        # the dates are sessions, so convert to calendar days for the same rule the US list uses
        try:
            cal = (datetime.strptime(dates[n], "%Y-%m-%d") - datetime.strptime(dates[start], "%Y-%m-%d")).days
        except Exception:
            cal = days
        if cal > max_days:
            continue
        yr = slice(max(0, n - 251), n + 1)
        high52 = max(x for x in (hi[yr] or c[yr]) if x is not None)
        low_base = min(x for x in (lo[max(0, start - 60):n + 1] or c[max(0, start - 60):n + 1]) if x is not None)
        off_high = (c[n] / high52 - 1) * 100
        gain = (c[n] / low_base - 1) * 100 if low_base else None
        ext = (c[n] / s150[n] - 1) * 100
        vols = [v for v in (p.get("volume") or [])[-30:] if v is not None]
        turnover = (sum(vols) / len(vols)) * c[n] if vols else None
        q = quotes.get(ticker) or [None, None, None]
        out.append({
            "sym": ticker, "sector": sector, "industry": industry,
            "price": c[n], "chg": q[1] if len(q) > 1 else None, "adr": adr, "turnover": turnover,
            "daysInStage": cal, "offHigh": round(off_high, 1), "gain": round(gain, 1) if gain is not None else None,
            "actionable": off_high >= -25 and ext <= 40,
            "indRankFrom": rank_of(past, industry) if past else None,
            "indRankTo": rank_of(now, industry) if now else None, "marketCap": market_cap,
        })
    out.sort(key=lambda x: x["daysInStage"])
    return out[:limit]


def _compute_breakout_signals(country, max_days=14, limit=60):
    """Names that flipped into Stage 2 within the last couple of weeks --
    exactly TMLE's own actionable logic, just surfaced the moment it fires
    instead of waiting for someone to go looking for it in the leaderboard.

    Reuses tmle_leaders.jsonl's own episode_start/actionable/drawdown/gain
    fields rather than recomputing any of that: this is the same Stage 2 /
    actionable read the TMLE Leaders page already shows, filtered down to
    "started within max_days". Only ever non-empty where TMLE runs (US).
    """
    cfg = config.COUNTRIES[country]
    if not cfg.get("run_tmle"):
        return _compute_price_stage2_signals(country, max_days=max_days, limit=limit)

    data_dir_ = config.data_dir(country)
    leaders_rows = store.read_jsonl(os.path.join(data_dir_, "tmle_leaders.jsonl"))
    if not leaders_rows:
        return []
    latest = leaders_rows[-1]
    as_of = latest.get("date")
    if not as_of:
        return []
    as_of_dt = datetime.strptime(as_of, "%Y-%m-%d")

    classification = _load_classification(country)
    quotes_path = os.path.join(data_dir_, "hilo_quotes.json")
    quotes = {}
    if os.path.exists(quotes_path):
        with open(quotes_path, encoding="utf-8") as f:
            quotes = json.load(f)

    industry_rows = store.read_jsonl(os.path.join(data_dir_, "industry_ranks.jsonl"))

    def industry_rank_trend(industry, lookback=20):
        """(rank ~lookback sessions ago, rank today) for one industry, or
        (None, None) if it can't be found in either snapshot."""
        if not industry_rows or not industry:
            return None, None
        past_idx = max(0, len(industry_rows) - 1 - lookback)

        def rank_of(day):
            for item in day.get("industries", []):
                if item.get("industry") == industry:
                    return item.get("rank")
            return None
        return rank_of(industry_rows[past_idx]), rank_of(industry_rows[-1])

    tdir = config.ticker_dir(country)
    signals = []
    for row in latest.get("leaders", []):
        if row.get("stage") != 2:
            continue
        episode_start = row.get("episode_start")
        if not episode_start:
            continue
        try:
            started = datetime.strptime(episode_start, "%Y-%m-%d")
        except ValueError:
            continue
        days_in_stage = (as_of_dt - started).days
        if days_in_stage < 0 or days_in_stage > max_days:
            continue

        ticker = row["ticker"]
        tags = classification.get(ticker) or [None, None, None, None]
        sector, industry = tags[0], tags[1]
        market_cap = tags[3] if len(tags) > 3 else None
        quote = quotes.get(ticker) or [None, None, None]
        adr = quote[2] if len(quote) > 2 else None
        close_price = quote[0]

        # Turnover: price times a plain trailing 30-session average volume --
        # same definition the stock pin's "Avg turnover" stat already uses.
        turnover = None
        price_path = os.path.join(tdir, ticker + ".json")
        if os.path.exists(price_path):
            try:
                with open(price_path, encoding="utf-8") as f:
                    p = json.load(f)
                vols = [v for v in (p.get("volume") or [])[-30:] if v is not None]
                closes = p.get("close") or []
                if closes:
                    close_price = closes[-1]
                if vols:
                    turnover = (sum(vols) / len(vols)) * (close_price or 0)
            except Exception:
                pass

        rank_from, rank_to = industry_rank_trend(industry)

        signals.append({
            "sym": ticker, "sector": sector, "industry": industry,
            "price": close_price, "chg": quote[1],
            "adr": adr, "turnover": turnover,
            "daysInStage": days_in_stage,
            "offHigh": row.get("drawdown"), "gain": row.get("gain"),
            "actionable": bool(row.get("actionable")),
            "indRankFrom": rank_from, "indRankTo": rank_to, "marketCap": market_cap,
        })

    signals.sort(key=lambda s: s["daysInStage"])
    return signals[:limit]


def _ema_series(values, period):
    """Plain EMA over a list, None carried through as a hold rather than a
    reset -- a data gap doesn't erase the average, it just has nothing new
    to blend in that day. Same definition dashboard.js's emaSeries() uses."""
    k = 2 / (period + 1)
    out = []
    prev = None
    for v in values:
        if v is None:
            out.append(prev)
            continue
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def _load_ticker_universe(country, quotes):
    """{ticker: (sector, industry, adr, market_cap)} for every classified
    name -- the shared starting point for both signal scanners below, so
    each only opens a ticker's own price file once it already knows the
    name is worth looking at (has a sector, has an ADR reading)."""
    classification = _load_classification(country)
    out = {}
    for ticker, tags in classification.items():
        if not tags or not tags[0]:
            continue
        quote = quotes.get(ticker)
        adr = quote[2] if quote and len(quote) > 2 else None
        market_cap = tags[3] if len(tags) > 3 else None
        out[ticker] = (tags[0], tags[1] if len(tags) > 1 else None, adr, market_cap)
    return out


def _compute_earnings_signals(country, lookback_days=5, min_gap=5.0, min_range=8.0,
                               min_vol_mult=2.0, limit=60):
    """A clean gap up, OR a wide-range day that gave back most of its gain --
    both say the same thing: something changed. Scanned straight off each
    ticker's own price file (open/high/low/close/volume, already published),
    not gated on TMLE at all -- this is why it can cover India too, unlike
    Stage 2 breakout which genuinely needs TMLE's stage classification and
    has no India equivalent yet.
    """
    data_dir_ = config.data_dir(country)
    quotes_path = os.path.join(data_dir_, "hilo_quotes.json")
    quotes = {}
    if os.path.exists(quotes_path):
        with open(quotes_path, encoding="utf-8") as f:
            quotes = json.load(f)
    universe = _load_ticker_universe(country, quotes)

    tdir = config.ticker_dir(country)
    signals = []
    for ticker, (sector, industry, adr, market_cap) in universe.items():
        path = os.path.join(tdir, ticker + ".json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except Exception:
            continue
        closes = p.get("close") or []
        n = len(closes) - 1
        if n < 35:
            continue
        opens, highs, lows, vols = p.get("open") or [], p.get("high") or [], p.get("low") or [], p.get("volume") or []
        e200 = signal_scan.ema(closes, 200) if n >= 215 else None

        best = None
        for days_ago in range(0, min(lookback_days, n)):
            i = n - days_ago
            if i < 31 or closes[i] is None or closes[i - 1] is None:
                continue
            prev_close = closes[i - 1]
            if not prev_close:
                continue
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if o is None or h is None or l is None:
                continue
            gap = (o / prev_close - 1) * 100
            rng = (h - l) / prev_close * 100
            chg = (c / prev_close - 1) * 100
            trail_vols = [v for v in vols[max(0, i - 30):i] if v is not None]
            if not trail_vols or vols[i] is None:
                continue
            vol_mult = vols[i] / (sum(trail_vols) / len(trail_vols)) if sum(trail_vols) else 0
            if vol_mult < min_vol_mult or (gap < min_gap and rng < min_range):
                continue
            # A gap up that round-trips to a red close ("gap and crap") is a
            # bearish reversal, not the bullish catalyst this signal is for
            # -- long-only for now, same as the short side being explicitly
            # deferred. Requiring the close to hold AT OR ABOVE the PRIOR
            # close (chg >= 0) keeps a wide-range day that gave back some of
            # its intraday high (still a real signal, still finished green)
            # while dropping anything that finished the session net negative.
            if chg < 0:
                continue
            # Trend gate: the name must already be at or above its 200 EMA (within 3% below counts as converging)
            # and that average must not be falling hard. Gaps out of a deep decline belong to the Stage 4->1 list.
            if e200 is not None and i >= 22 and e200[i - 1] and e200[i - 21]:
                if closes[i - 1] < e200[i - 1] * 0.97 or e200[i - 1] < e200[i - 21] * 0.97:
                    continue
            giveback = 0.0
            if h > o:
                giveback = max(0.0, (h - c) / (h - o) * 100) if h != o else 0.0
            best = {"daysAgo": days_ago, "gap": round(gap, 1), "range": round(rng, 1),
                    "chg": round(chg, 2), "volMult": round(vol_mult, 1),
                    "giveback": round(min(giveback, 100), 0), "price": c}
            break  # most recent qualifying day wins; older ones are noise once a fresher one fired

        if best is None:
            continue
        trail_vols = [v for v in vols[max(0, n - 30):n] if v is not None]
        turnover = (sum(trail_vols) / len(trail_vols)) * closes[n] if trail_vols and closes[n] else None
        signals.append(dict(best, sym=ticker, sector=sector, industry=industry,
                             adr=adr, turnover=turnover, marketCap=market_cap))

    signals.sort(key=lambda s: (s["daysAgo"], -s["volMult"]))
    return signals[:limit]


def _compute_cup_signals(country, min_correction=15.0, max_correction=40.0,
                          window=130, limit=250):   # was 60: illiquid names filled the slots and pushed out BSE
    """A real reset, not a crack: price ran up, corrected 15-40% into a
    rounded low, and is on its way back. Same price-file scan as the
    earnings signal, needs no TMLE -- covers India the same way.
    """
    data_dir_ = config.data_dir(country)
    quotes_path = os.path.join(data_dir_, "hilo_quotes.json")
    quotes = {}
    if os.path.exists(quotes_path):
        with open(quotes_path, encoding="utf-8") as f:
            quotes = json.load(f)
    universe = _load_ticker_universe(country, quotes)

    tdir = config.ticker_dir(country)
    signals = []
    for ticker, (sector, industry, adr, market_cap) in universe.items():
        path = os.path.join(tdir, ticker + ".json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except Exception:
            continue
        closes = p.get("close") or []
        n = len(closes) - 1
        if n < window:
            continue
        start = n - window
        win_closes = closes[start:n + 1]
        if any(v is None for v in win_closes):
            continue

        # Peak excludes the most recent 10 sessions -- "the peak" has to be
        # something the price has already turned away from, not today.
        peak_search = win_closes[:-10] if len(win_closes) > 10 else win_closes
        if not peak_search:
            continue
        peak_rel = max(range(len(peak_search)), key=lambda i: peak_search[i])
        peak_idx = start + peak_rel
        trough_slice = closes[peak_idx:n + 1]
        trough_rel = min(range(len(trough_slice)), key=lambda i: trough_slice[i])
        trough_idx = peak_idx + trough_rel

        peak_close, trough_close, last_close = closes[peak_idx], closes[trough_idx], closes[n]
        if not peak_close or peak_close <= 0:
            continue
        correction = (peak_close - trough_close) / peak_close * 100
        if not (min_correction <= correction <= max_correction):
            continue

        span = peak_close - trough_close
        recovery = ((last_close - trough_close) / span * 100) if span > 0 else 0

        ema10 = _ema_series(closes, 10)[n]
        ema20 = _ema_series(closes, 20)[n]
        ema50 = _ema_series(closes, 50)[n]
        if None in (ema10, ema20, ema50) or not last_close:
            ema_state = "converged"
        else:
            spread_pct = (max(ema10, ema20, ema50) - min(ema10, ema20, ema50)) / last_close * 100
            if spread_pct < 3:
                ema_state = "converged"
            elif ema10 > ema20 > ema50 and last_close > ema10:
                ema_state = "re-extending"
            else:
                ema_state = "diverging"

        quote = quotes.get(ticker) or [None, None]
        vols = p.get("volume") or []
        trail_vols = [v for v in vols[max(0, n - 30):n] if v is not None]
        turnover = (sum(trail_vols) / len(trail_vols)) * last_close if trail_vols else None

        signals.append({
            "sym": ticker, "sector": sector, "industry": industry, "adr": adr,
            "turnover": turnover, "price": last_close, "chg": quote[1],
            "correction": round(correction, 0), "cupDays": n - peak_idx,
            "recovery": round(max(0, min(recovery, 300)), 0), "emaState": ema_state,
            "marketCap": market_cap,
        })

    # Closest to exactly 100% (right at the old high — the textbook
    # resolution point) sorts first, not just highest recovery. Ranking by
    # raw recovery alone surfaced only names already well past their old
    # high and long since broken out, which is a different, later story
    # than "coming out of the cup" — every single result landed at the same
    # capped value the first time this ran, which is what caught it.
    signals.sort(key=lambda s: abs(s["recovery"] - 100))
    return signals[:limit]


# One entry per trading day, per country -- "did I see this fire this week"
# needs the days to actually be kept, not just today's live snapshot. Keyed
# by date so re-rendering the SAME day (testing, a retry) overwrites that
# day's entry rather than duplicating it; a new date appends. Trimmed to the
# last 10 sessions on write -- two trading weeks is plenty for a "what did I
# miss" glance without the file growing forever.
def _signal_profiles(country, symbols, budget_s=100):
    """Company name, exchange and a short description for every name that has fired a signal, from FMP's profile
    endpoint. Cached in data/<country>/signal_profiles.json so a nightly run only fetches the names it has not seen."""
    if country != "US":
        return {}
    path = os.path.join(config.data_dir(country), "signal_profiles.json")
    cache = {}
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        pass
    todo = [s for s in sorted(set(symbols)) if s not in cache]
    if todo:
        import time
        import requests
        key = os.environ.get("FMP_API_KEY")
        if not key:
            try:
                import main as _main
                key = _main.api_key_from_env_file()
            except Exception:
                key = None
        started = time.time()
        for sym in todo:
            if not key or time.time() - started > budget_s:
                break
            try:
                r = requests.get("https://financialmodelingprep.com/stable/profile", params={"symbol": sym, "apikey": key}, timeout=15)
                row = (r.json() or [{}])[0] if r.status_code == 200 else {}
            except Exception:
                row = {}
            desc = (row.get("description") or "").strip()
            if len(desc) > 260:
                desc = desc[:260].rsplit(" ", 1)[0] + "\u2026"
            name = (row.get("companyName") or "").replace(" Common Stock", "").strip()
            cache[sym] = {"n": name, "x": row.get("exchange") or "", "d": desc}
            time.sleep(0.2)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            pass
    return {s: cache[s] for s in symbols if s in cache}


SIGNAL_TYPES = ("breakout", "earnings", "cup", "vcp", "breakdown")


def _scan_price_setups(country, quotes=None):
    """One pass over every classified name for the price-only setups: Stage 4->1 reclaim, VCP, Stage 4 breakdown."""
    data_dir_ = config.data_dir(country)
    quotes = quotes or {}
    qp = os.path.join(data_dir_, "hilo_quotes.json")
    if not quotes and os.path.exists(qp):
        with open(qp, encoding="utf-8") as f:
            quotes = json.load(f)
    universe = _load_ticker_universe(country, quotes)
    industry_rows = store.read_jsonl(os.path.join(data_dir_, "industry_ranks.jsonl"))

    def rank_of(day, industry):
        for item in (day or {}).get("industries", []):
            if item.get("industry") == industry:
                return item.get("rank")
        return None
    past = industry_rows[max(0, len(industry_rows) - 21)] if industry_rows else None
    now = industry_rows[-1] if industry_rows else None
    tdir = config.ticker_dir(country)
    out = {"breakout": [], "vcp": [], "breakdown": []}
    hist = {}   # {date: {type: [symbols]}} for the sessions whose log rows still need the current rules
    # Which of the last 10 sessions still carry rows from the old rules (or none): those are re-derived by running the same
    # scanners as of each past session, so the day-by-day views are real history, not "everything fired today".
    log_rows = {r["date"]: r for r in store.read_jsonl(os.path.join(data_dir_, "signals_log.jsonl"))}
    ref_dates = None
    for ticker in universe:
        path = os.path.join(tdir, ticker + ".json")
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    ref_dates = json.load(f).get("dates") or None
            except Exception:
                ref_dates = None
            if ref_dates and len(ref_dates) > 300:
                break
    offsets = [0]
    state = {}   # {offset: {type: set(symbols)}} -- the full "is it true that day" set, to find which names are NEW each day
    if ref_dates:
        for off in range(1, 10):
            d = ref_dates[-1 - off]
            if (log_rows.get(d) or {}).get("v") != 2:
                offsets.append(off)
    ref_set = set(ref_dates[-10:]) if ref_dates else set()
    for ticker, (sector, industry, adr, market_cap) in universe.items():
        path = os.path.join(tdir, ticker + ".json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except Exception:
            continue
        if not signal_scan._clean(p):
            continue
        for off in sorted(set(offsets) | {o + 1 for o in offsets}):
            if off == 0:
                continue
            n0 = len(p["close"]) - 1 - off
            if n0 < 150:
                continue
            for key, fn in (("breakout", signal_scan.reclaim), ("vcp", signal_scan.vcp_any), ("breakdown", signal_scan.breakdown)):
                try:
                    if fn(p, n=n0):
                        state.setdefault(off, {}).setdefault(key, set()).add(ticker)
                except Exception:
                    pass
        c = p["close"]
        vols = [v for v in (p.get("volume") or [])[-30:] if v is not None]
        base = {"sym": ticker, "sector": sector, "industry": industry, "adr": adr, "marketCap": market_cap,
                "price": c[-1], "chg": round((c[-1] / c[-2] - 1) * 100, 2) if len(c) > 1 and c[-2] else None,
                "turnover": (sum(vols) / len(vols)) * c[-1] if vols and c[-1] else None,
                "indRankFrom": rank_of(past, industry), "indRankTo": rank_of(now, industry)}
        for key, fn in (("breakout", signal_scan.reclaim), ("vcp", signal_scan.vcp_any), ("breakdown", signal_scan.breakdown)):
            try:
                r = fn(p)
            except Exception:
                r = None
            if r:
                out[key].append(dict(base, **r))
    # New each day = true that day but not the day before. Today's live lists are the offset-0 state.
    if ref_dates:
        state[0] = {k: {x["sym"] for x in v} for k, v in out.items()}
        for off in offsets:
            day = ref_dates[-1 - off]
            hist[day] = {k: sorted(state.get(off, {}).get(k, set()) - state.get(off + 1, {}).get(k, set())) for k in out}
    out["breakout"].sort(key=lambda x: x["daysAgo"])
    out["vcp"].sort(key=lambda x: (x["sub"] != "Breakout", x.get("method") == "classic", abs(x.get("distPct") or 0)))
    out["breakdown"].sort(key=lambda x: x["daysAgo"])
    return {k: v[:250] for k, v in out.items()}, hist      # the page filters by liquidity; a tight cap dropped liquid names


def _attach_stage(country, lists):
    """A plain Stage chip (1-4) on every signal row, from the 50/200 EMAs of the name's own price file."""
    tdir = config.ticker_dir(country)
    cache = {}
    for lst in lists:
        for s in lst:
            sym = s["sym"]
            if sym not in cache:
                try:
                    with open(os.path.join(tdir, sym + ".json"), encoding="utf-8") as f:
                        p = json.load(f)
                    c = p["close"]
                    cache[sym] = signal_scan.stage_chip(c, signal_scan.ema(c, 50), signal_scan.ema(c, 200), len(c) - 1)
                except Exception:
                    cache[sym] = None
            s["stage"] = cache[sym]


def _update_signals_log(country, date, lists, hist=None):
    if not date:
        return
    path = os.path.join(config.data_dir(country), "signals_log.jsonl")
    rows = store.read_jsonl(path)
    by_date = {r["date"]: r for r in rows}
    for day, types in (hist or {}).items():
        row = by_date.setdefault(day, {"date": day})
        for typ in ("breakout", "vcp", "breakdown"):
            row[typ] = types.get(typ, [])
        row["v"] = 2
    rows = list(by_date.values())
    entry = {"date": date, "v": 2}
    old = by_date.get(date) or {}
    for typ in SIGNAL_TYPES:
        entry[typ] = [s["sym"] for s in lists.get(typ, [])]
        if hist and date in hist and typ in hist[date]:
            entry[typ] = hist[date][typ]
    rows = [r for r in rows if r.get("date") != date]
    rows.append(entry)
    rows.sort(key=lambda r: r["date"])
    rows = rows[-10:]
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
    return rows


def _tmle_latest(country):
    """Most recent leaderboard row, plus the score changes that drive the
    emerging view. Both are derived here rather than in the browser: the full
    score history is megabytes, and the page only needs the answer."""
    data_dir = config.data_dir(country)
    leaders_rows = store.read_jsonl(os.path.join(data_dir, "tmle_leaders.jsonl"))
    score_rows = store.read_jsonl(os.path.join(data_dir, "tmle_scores.jsonl"))
    if not leaders_rows:
        return {"date": None, "leaders": [], "emerging": []}

    latest = leaders_rows[-1]
    leaders = latest.get("leaders", [])
    broken = latest.get("broken", [])

    # Attach each name's sector/industry here rather than shipping the whole
    # classification map to these pages — 250 rows need 250 lookups, not 3,300.
    classification = _load_classification(country)
    for item in leaders + broken:
        tags = classification.get(item["ticker"])
        if tags:
            item["sector"], item["industry"] = tags[0], tags[1]

    def scores_at(offset):
        """Composite by ticker `offset` checkpoints back (one per week)."""
        if len(score_rows) <= offset:
            return {}
        row = score_rows[-1 - offset]
        return dict(zip(row.get("t", []), row.get("c", [])))

    now, four, twelve = scores_at(0), scores_at(4), scores_at(12)
    emerging = []
    for item in leaders:
        ticker = item["ticker"]
        if not item.get("actionable"):
            continue
        current = now.get(ticker)
        if current is None:
            continue
        entry = dict(item)
        entry["d4"] = round(current - four[ticker], 1) if ticker in four else None
        entry["d12"] = round(current - twelve[ticker], 1) if ticker in twelve else None
        emerging.append(entry)
    # A name with no prior reading is new to the scored set, which is itself
    # interesting — sort those last rather than dropping them.
    emerging.sort(key=lambda e: (e["d4"] is not None, e["d4"] or 0), reverse=True)

    return {"date": latest["date"], "leaders": leaders, "broken": broken,
            "counts": latest.get("counts", {}), "emerging": emerging[:60]}


def _screener_body():
    return """
<div class="empty-note">Counts are <b>distinct companies</b> over the selected period, not daily totals — a stock printing highs five days running is one company, not five. Pick a lookback, a period, then filter and click any row to send the ticker to the other panels.</div>
<div class="screener-controls">
  <div class="tf-toggle" id="hilo-index"></div>
  <div class="tf-toggle" id="hilo-window"></div>
  <div class="tf-toggle" id="hilo-side"></div>
</div>
<div class="hilo-pair">
  <div class="hilo-side"><div class="card-value up" data-hi>&nbsp;</div>
    <div class="hilo-label" data-hi-label>&nbsp;</div></div>
  <div class="hilo-side"><div class="card-value down" data-lo>&nbsp;</div>
    <div class="hilo-label" data-lo-label>&nbsp;</div></div>
</div>
<div class="hilo-lead"></div>
<div class="tf-toggle" id="hilo-timeframe"></div>
<div class="tf-toggle" id="hilo-chart-view"></div>
<div class="empty-note" id="hilo-chart-verdict" style="margin-bottom:8px"></div>
<div class="chart-wrap"><canvas id="hilo-screener-canvas"></canvas></div>
<div class="screener-filters">
  <span class="filter-label">ADR</span>
  <div class="tf-toggle" id="hilo-adr"></div>
  <select id="hilo-sector"><option value="">All sectors</option></select>
  <select id="hilo-industry"><option value="">All industries</option></select>
  <input type="search" id="hilo-search" placeholder="Filter by ticker">
  <span id="hilo-result-count"></span>
</div>
<div class="table-wrap"><table id="hilo-screener-table">
  <thead><tr>
    <th data-sort="ticker">Ticker</th>
    <th data-sort="sector">Sector</th>
    <th data-sort="industry">Industry</th>
    <th data-sort="close">Close</th>
    <th data-sort="chg">1D %</th>
    <th data-sort="adr" title="Average daily range over 20 sessions: mean of high/low - 1. How much room the stock gives you intraday.">ADR %</th>
    <th data-sort="adn" title="A-E: the 13-week up/down volume ratio ranked in fifths (A = top). IBD's own formula is not published, so this approximates it.">A&ndash;E</th>
    <th data-sort="dist" title="Distribution days / accumulation days in the last 25 sessions: down on higher volume / up on higher volume.">Dist / Acc</th>
    <th data-sort="hits" title="Sessions in the selected period on which it printed a new high or low">Sessions</th>
    <th data-sort="last" title="Most recent session on which it printed one">Latest</th>
  </tr></thead><tbody></tbody>
</table></div>
""".strip() + "\n" + _stock_body() + "\n" + SCREENER_LAYOUT


# Screener layout (Nov 2026): filters in one band on top, the stock in the centre, the names on the
# right like a TradingView watchlist. Up/Down arrows move through the names; the list collapses (button
# or backslash) and remembers it. It only re-arranges the panel's own elements, which keep their ids, so
# dashboard.js runs unchanged. The counts and the cumulative chart above the filters are hidden here.
SCREENER_LAYOUT = r"""
<style id="screener-layout-css">
html,body{height:100%}
body.sx{display:flex;flex-direction:column;height:100vh;overflow:hidden}
body.sx > header{flex:none}
body.sx main{flex:1;min-height:0;max-width:none!important;width:100%;margin:0!important;padding:0!important;display:grid;
  grid-template-columns:minmax(0,1fr) var(--sx-listw,400px);grid-template-rows:auto minmax(0,1fr);gap:0}
body.sx.sx-collapsed main{--sx-listw:38px}
/* things above the filters that are not needed here */
body.sx main > .empty-note, body.sx .hilo-pair, body.sx .hilo-lead, body.sx #hilo-chart-view, body.sx #hilo-chart-verdict, body.sx main > .chart-wrap{display:none!important}
/* top bar: every filter, in one band */
.sx-top{grid-column:1/-1;display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:8px 14px;border-bottom:1px solid var(--border);background:var(--panel-bg)}
.sx-top .screener-controls,.sx-top .screener-filters{display:contents}
.sx-top .tf-toggle{margin:0!important}
.sx-top .sx-sep{width:1px;height:22px;background:var(--border)}
.sx-top .sx-break{flex-basis:100%;height:0}
.sx-top select{max-width:160px}
.sx-top input[type=search],.sx-top input[type=text]{max-width:140px}
/* centre: the stock exactly as before, just narrower */
.sx-center{grid-column:1;grid-row:2;min-width:0;overflow:auto;padding:8px 14px 30px}
.sx-center #stock-panel{margin:0!important}
/* right: the names */
.sx-list{grid-column:2;grid-row:2;min-width:0;display:flex;flex-direction:column;border-left:1px solid var(--border);background:var(--panel-bg)}
.sx-lhead{display:flex;align-items:center;gap:8px;padding:8px 10px;border-bottom:1px solid var(--border);font-size:12px;color:var(--text-dim)}
.sx-lhead b{color:var(--text);font-size:13px}
.sx-lhead .sx-keys{margin-left:auto;font-size:11px;white-space:nowrap}
.sx-lhead kbd{font:500 10px ui-monospace,monospace;border:1px solid var(--border);border-bottom-width:2px;border-radius:4px;padding:0 4px}
.sx-btn{flex:none;width:26px;height:26px;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);color:var(--text-dim);cursor:pointer;font-size:15px;line-height:1}
.sx-btn:hover{color:var(--text);border-color:var(--text-dim)}
.sx-list .table-wrap{flex:1;min-height:0;overflow:auto!important;max-height:none!important;margin:0!important;border:0!important;border-radius:0!important}
.sx-list table{font-size:12.5px;width:100%}
.sx-list th:nth-child(2),.sx-list td:nth-child(2),.sx-list th:nth-child(3),.sx-list td:nth-child(3),
.sx-list th:nth-child(8),.sx-list td:nth-child(8),.sx-list th:nth-child(10),.sx-list td:nth-child(10){display:none}
.sx-list th{position:sticky;top:0;z-index:2;background:var(--panel-bg);font-size:11px;padding:6px 6px!important}
.sx-list td{padding:5px 6px!important;white-space:nowrap}
.sx-list tr.selected td{background:color-mix(in srgb, var(--accent) 14%, transparent)!important}
.sx-list tr.selected td:first-child{box-shadow:inset 3px 0 0 var(--accent)}
.sx-list tbody tr{cursor:pointer}
/* collapsed: a slim strip with the expand button */
.sx-collapsed .sx-list .table-wrap,.sx-collapsed .sx-lhead > :not(.sx-btn){display:none!important}
.sx-collapsed .sx-lhead{flex-direction:column;padding:8px 5px;border:0}
.sx-collapsed .sx-list{cursor:pointer}
.sx-vlabel{display:none;writing-mode:vertical-rl;font-size:12px;color:var(--text-dim);margin:10px auto 0;letter-spacing:.04em}
.sx-collapsed .sx-vlabel{display:block}
</style>
<script id="screener-layout-js">
(function(){
  document.body.classList.add("sx");
  var main = document.querySelector("main");
  var top = document.createElement("div"); top.className = "sx-top";
  var ctr = document.createElement("div"); ctr.className = "sx-center";
  var list = document.createElement("aside"); list.className = "sx-list"; list.setAttribute("aria-label", "Names");
  var q = function(s){ return main.querySelector(s); };
  // top band: index, window, highs/lows, period | ADR, cap, $ volume, sector, industry, ticker, presets
  [q(".screener-controls"), q("#hilo-timeframe")].forEach(function(n){ if (n) top.appendChild(n); });
  var sep = document.createElement("span"); sep.className = "sx-break"; top.appendChild(sep);
  top.appendChild(q(".screener-filters"));
  // right list
  var head = document.createElement("div"); head.className = "sx-lhead";
  head.innerHTML = '<button type="button" class="sx-btn" id="sx-toggle" title="Hide the list (\\)">\u203a</button><b>Names</b><span id="sx-count"></span><span class="sx-keys"><kbd>\u2191</kbd> <kbd>\u2193</kbd> to move</span><span class="sx-vlabel">Names</span>';
  list.appendChild(head);
  list.appendChild(q(".table-wrap"));
  var rc = document.getElementById("hilo-result-count"); if (rc) head.querySelector("#sx-count").appendChild(rc);
  ctr.appendChild(q("#stock-panel"));
  main.insertBefore(top, main.firstChild);
  main.appendChild(ctr); main.appendChild(list);

  function setCollapsed(on){
    document.body.classList.toggle("sx-collapsed", on);
    var b = document.getElementById("sx-toggle"); b.textContent = on ? "\u2039" : "\u203a"; b.title = on ? "Show the list (\\)" : "Hide the list (\\)";
    try { localStorage.setItem("sx-collapsed", on ? "1" : ""); } catch (e) {}
  }
  head.querySelector("#sx-toggle").addEventListener("click", function(e){ e.stopPropagation(); setCollapsed(!document.body.classList.contains("sx-collapsed")); });
  list.addEventListener("click", function(){ if (document.body.classList.contains("sx-collapsed")) setCollapsed(false); });
  try { if (localStorage.getItem("sx-collapsed")) setCollapsed(true); } catch (e) {}

  function rows(){ return Array.prototype.filter.call(list.querySelectorAll("tbody tr[data-ticker]"), function(r){ return r.offsetParent !== null || document.body.classList.contains("sx-collapsed"); }); }
  document.addEventListener("keydown", function(ev){
    var t = ev.target || {}, typing = /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || "");
    if (typing || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.key === "\\"){ ev.preventDefault(); setCollapsed(!document.body.classList.contains("sx-collapsed")); return; }
    if (ev.key !== "ArrowDown" && ev.key !== "ArrowUp") return;
    var rs = rows(); if (!rs.length) return;
    ev.preventDefault();
    var i = rs.findIndex(function(r){ return r.classList.contains("selected"); });
    var j = i < 0 ? 0 : Math.max(0, Math.min(rs.length - 1, i + (ev.key === "ArrowDown" ? 1 : -1)));
    if (j === i) return;
    rs[j].click();
    rs[j].scrollIntoView({block:"nearest"});
  });
  // when the list first fills, open the top name so the chart is never empty
  var tb = list.querySelector("tbody");
  new MutationObserver(function(){ if (!tb.querySelector("tr.selected") && !document.getElementById("stock-body").children.length){ var r = tb.querySelector("tr[data-ticker]"); if (r) r.click(); } }).observe(tb, {childList:true});
})();
</script>
"""


def _moneyflows_body():
    # One index, one Longs/Shorts side, all three windows (13/26/52W) stacked
    # and pre-drilled to sector -> industry -> stocks, with a running log of
    # whatever's currently drilled in each window so a full pass never needs
    # writing down. Replaces the old heatmap/composition view; the ticker-
    # level lookup that used to live only in the Screener is folded in here
    # too (Screener itself stays, for direct ticker/ADR searches).
    return """
<div class="bi-tabs" id="mf-tabs"></div>
<div id="mf-explore"></div>
<div id="mf-classic" hidden>
<div class="empty-note">Where new highs and new lows are concentrated, drilled from sector to
industry to the actual stocks — for one index and one side (Longs/Shorts) at a time, across all
three windows at once. Click any sector or industry bar to re-drill that window, double-click an
industry name to open its full Lookup; the log above remembers what you found in each.</div>
<div class="mf-controls">
  <div class="tf-toggle" id="mf-index"></div>
  <div class="mf-side" id="mf-side"></div>
  <div class="search-wrap" style="position:relative">
    <input class="industry-search" id="mf-search" placeholder="Jump to an industry…" autocomplete="off">
    <div class="search-dropdown" id="mf-dropdown"></div>
  </div>
</div>
<div class="pass-log" id="mf-log">
  <div class="pass-log-label"><span>This pass, kept automatically</span><span id="mf-log-ctx"></span></div>
  <div id="mf-log-rows"></div>
</div>
<div id="mf-blocks"></div>
</div>
""".strip() + "\n" + _stock_pin_html()


def _stock_pin_html():
    return """
<div class="stock-pin" id="stock-pin">
  <div class="stock-pin-head">
    <div class="stock-pin-title"><img class="stock-pin-logo" id="pin-logo" alt=""
      onerror="this.style.visibility='hidden'"><b id="pin-symbol"></b> <span id="pin-name"></span></div>
    <span style="display:flex;gap:4px;align-items:center"><button class="pin-star" id="pin-star" title="Add to watchlist" aria-label="Add to watchlist">&#9733;</button>
    <button class="stock-pin-close" id="pin-close" aria-label="Close">&times;</button></span>
  </div>
  <div class="stock-pin-body">
    <span class="stock-pin-price" id="pin-price"></span><span class="stock-pin-chg" id="pin-chg"></span>
    <span class="stock-pin-stage" id="pin-stage"></span>
    <div class="stock-pin-who" id="pin-who"></div>
    <div class="stock-pin-verdict" id="pin-verdict"></div>
    <div class="stock-pin-stats" id="pin-stats"></div>
    <div class="lw-chart" id="pin-chart" style="flex:1 1 auto; min-height:80px; margin-top:10px"></div>
  </div>
  <div class="stock-pin-foot">Pinned here — keeps the drill open behind it. <a href="#" id="pin-open">Open full Stock Lookup &rarr;</a></div>
</div>
""".strip()


def _screener_payload(country):
    """Everything the screener page needs, and nothing else.

    The stored counts file carries a per-sector breakdown for every session and
    window, which the screener's chart does not use — stripping it here halves
    the page weight, and a Notion embed has to parse all of it before first
    paint.
    """
    data_dir = config.data_dir(country)

    def _read_json(name, default):
        path = os.path.join(data_dir, name)
        if not os.path.exists(path):
            return default
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    counts = store.read_jsonl(os.path.join(data_dir, "hilo_counts.jsonl"))
    compact = []
    for row in counts:
        entry = {"date": row["date"]}
        for key in ("w13", "w26", "w52"):
            w = row.get(key) or {}
            entry[key] = {"hi": w.get("hi", 0), "lo": w.get("lo", 0)}
        compact.append(entry)

    # Member counts over the SCREENER's universe (every priced name), not the
    # breadth universe — the composition chart divides by these, and dividing a
    # 3,311-name count by 1,500-name weights would overstate every group.
    classification = _load_classification(country)
    quotes = _read_json("hilo_quotes.json", {})
    accdist_stocks = _read_json("accdist_stocks.json", {})
    group_members = {"sector": {}, "industry": {}}
    for ticker, tags in classification.items():
        if ticker not in quotes or not tags:
            continue
        for idx, kind in ((0, "sector"), (1, "industry")):
            name = tags[idx] if len(tags) > idx else None
            if name:
                group_members[kind][name] = group_members[kind].get(name, 0) + 1

    return {
        "hiloCounts": compact,
        "hiloNames": _read_json("hilo_names.json", []),
        "quotes": quotes,
        "accdist": accdist_stocks,
        "classification": classification,
        "sectorMembers": sector_member_counts(country),
        "groupMembers": group_members,
        "indexMembership": _read_json("index_membership.json", {}),
        "screenerIndexes": [
            {"code": code, "label": label}
            for code, label, _tv in config.SCREENER_INDEXES.get(country, [])
        ],
        # Needed by the embedded Stock Context panel below the table (see
        # _screener_body) — clicking a row now shows that name's chart right
        # there instead of only sending the ticker to a different page.
        "tickerDir": config.TICKER_DIR_NAME,
        "benchmarkKeys": config.COUNTRIES[country]["largecap_keys"],
    }


def _freshness_body():
    # Local-hub only, same as Feedback Log: /api/freshness and
    # /api/freshness/sync only exist on the server behind this page, not on
    # the published static site. One row per data FILE (not per tab -- most
    # tabs share a handful of upstream funnels), both countries in one
    # table since this is an operational view, not a market view.
    return """
<div class="empty-note" id="fr-unavailable" style="display:none">
  This page reads live from the local hub's server, so it isn't reachable from a page served
  without one — including the published link. Open the local hub to see it.
</div>
<div id="fr-available">
  <div class="fr-summary-row" id="fr-summary-row">Loading&hellip;</div>
  <div class="fr-summary-note dim" id="fr-summary-note"></div>
  <div class="fr-actions-row">
    <button class="icon-btn" id="fr-sync-now">Sync data now</button>
    <span class="dim" id="fr-sync-status"></span>
  </div>
  <div class="fr-actions-row dim" style="font-size:11.5px">
    Breadth data also published at
    <a href="https://galaneil.github.io/neil-market-breadth-terminal/" target="_blank" rel="noopener">GitHub Pages</a>
    for Notion embeds — this hub reads the same files locally.
  </div>
  <div class="fr-actions-row dim" style="font-size:11.5px">
    Manual refresh on GitHub:
    <a href="https://github.com/galaneil/neil-market-breadth-terminal/actions/workflows/daily-us.yml"
       target="_blank" rel="noopener">US</a> &middot;
    <a href="https://github.com/galaneil/neil-market-breadth-terminal/actions/workflows/daily-in.yml"
       target="_blank" rel="noopener">India</a>
    — opens the Action's page, click "Run workflow" there. Runs on GitHub's servers, not this machine.
  </div>

  <div class="empty-note" style="margin-top:20px">
    One row per underlying data file, not per tab — most tabs share a handful of these, so a
    stale file here explains staleness across several tabs at once (see each row's "Feeds").
    <span class="fr-dot green"></span> synced to the last completed session ·
    <span class="fr-dot yellow"></span> a refresh is running right now ·
    <span class="fr-dot red"></span> behind, with the day count shown.
  </div>
  <div id="fr-table-wrap"></div>
</div>
""".strip()


def _architecture_body(country):
    """A plain-language map of where every number on this site actually comes
    from, so a stale or surprising figure can be traced back to its source
    instead of taken on faith. Built from the same config values the pipeline
    itself runs on, not hand-typed — this can't drift out of sync with what
    the code actually does the way a separate wiki page would."""
    cfg = config.COUNTRIES[country]
    other = next(c for c in config.COUNTRIES if c != country)
    other_cfg = config.COUNTRIES[other]
    cutoff_h, cutoff_m = cfg["session_final_after_utc"]
    price_src = "Financial Modeling Prep (FMP)" if cfg["price_source"] == "fmp" else "Yahoo Finance (yfinance)"
    workflow = f"daily-{country.lower()}.yml"
    vol_map = cfg.get("index_volume", {})
    vol_lines = "".join(
        f"<li><code>{key}</code> ({cfg['index_labels'].get(key, key)}) "
        f"&mdash; {'own volume from ' + price_src if sym == cfg['index_tickers'][key] else 'proxy: ' + sym}</li>"
        for key, sym in vol_map.items()
    )
    no_vol = [k for k in cfg["index_tickers"] if k not in vol_map]
    no_vol_line = (
        f"<li>{', '.join(cfg['index_labels'][k] for k in no_vol)} &mdash; "
        "no volume panel; the underlying source has no usable figure for these "
        "(near-zero or always-zero), so it's omitted rather than shown misleadingly.</li>"
        if no_vol else ""
    )

    return f"""
<div class="empty-note">How this page's own data actually gets here, end to end &mdash; for tracing a number back to its source rather than taking it on faith.</div>

<div class="arch-section">
  <h3>1. Where the numbers come from</h3>
  <table class="arch-table">
    <tr><td>Prices ({cfg['label']})</td><td>{price_src}</td></tr>
    <tr><td>Prices ({other_cfg['label']})</td><td>{"Financial Modeling Prep (FMP)" if other_cfg["price_source"] == "fmp" else "Yahoo Finance (yfinance)"}</td></tr>
    <tr><td>Sector / industry classification</td><td>TradingView's public screener &mdash; both markets</td></tr>
    <tr><td>Breadth universe</td><td>{"S&amp;P 1500 constituents (iShares IVV/IJH/IJR holdings CSVs)" if country == "US" else "Top 1,000 NSE names by market cap (from the TradingView classification pull itself &mdash; India has no free constituent list)"}</td></tr>
  </table>
</div>

<div class="arch-section">
  <h3>2. Pipeline order (src/main.py, one country at a time)</h3>
  <ol>
    <li>Pull TradingView classification (sector/industry tags, and India's universe)</li>
    <li>Build the breadth universe (S&amp;P 1500 for US; top-1000 by cap for India)</li>
    <li>Update the rolling price cache &mdash; new tickers get full history; existing ones get the last {config.RECENT_WINDOW_DAYS} days re-checked (not just today &mdash; see the reliability note below)</li>
    <li>Backfill index history (OHLC + EMA10/20/50 + volume where available) &mdash; fetched directly per index, independent of the breadth universe</li>
    <li>Backfill breadth internals (advance/decline, new highs/lows, % up/down) from the price cache</li>
    <li>Backfill sector and industry performance/rank</li>
    <li>Compute the Market Environment read (trend/participation/internals)</li>
    <li>Compute relative-strength ratings</li>
    <li>{"Run TMLE (leader-scoring engine) &mdash; US only, since it needs FMP fundamentals with no India coverage on this plan" if country == "US" else "(TMLE does not run for India &mdash; see note in step above)"}</li>
    <li>Render every page in docs/ from what was just written</li>
  </ol>
</div>

<div class="arch-section">
  <h3>3. Update schedule</h3>
  <table class="arch-table">
    <tr><td>{cfg['label']}</td><td>GitHub Action <code>{workflow}</code> &mdash; runs after {cfg['label']}'s own market close, independently of the other country</td></tr>
    <tr><td>Session cutoff</td><td>{cutoff_h:02d}:{cutoff_m:02d} UTC &mdash; today's bar is excluded entirely until the wall clock clears this, so a live/forming session is never mistaken for a finished one</td></tr>
    <tr><td>Self-healing</td><td>Every run recomputes the full trailing {config.CHART_BACKFILL_DAYS}-day window and upserts by date &mdash; a day that failed to price on one run fills itself in on the next successful one, automatically</td></tr>
  </table>
</div>

<div class="arch-section">
  <h3>4. Storage model</h3>
  <table class="arch-table">
    <tr><td><code>data/{cfg['data_subdir']}/*.jsonl</code></td><td>Permanent accumulating history, one row per session, git-tracked in <code>main</code>. This IS the chart history.</td></tr>
    <tr><td><code>docs/{cfg['docs_subdir'] + '/' if cfg['docs_subdir'] else ''}panel-*.html</code></td><td>Generated pages, one per panel, rebuilt fresh every run and git-tracked (so the last good render always survives a bad run).</td></tr>
    <tr><td><code>docs/{cfg['docs_subdir'] + '/' if cfg['docs_subdir'] else ''}tickers/</code></td><td>Per-ticker price files (chart depth back to 2020) &mdash; deliberately <b>not</b> git-tracked in main (thousands of files rewritten daily would bloat history for nothing); lives only on the <code>gh-pages</code> branch and this hub's local sync.</td></tr>
  </table>
</div>

<div class="arch-section">
  <h3>5. Known data caveats</h3>
  <ul>
    {vol_lines}
    {no_vol_line}
    <li>Russell 2000's own volume from FMP is byte-identical to the S&amp;P 500's every day &mdash; not real Russell volume, just a mirrored composite figure &mdash; which is why it uses IWM (the Russell 2000 ETF) as a proxy instead.</li>
  </ul>
</div>

<div class="arch-section">
  <h3>6. Reliability</h3>
  <p class="env-block-sub">FMP's real-time quote endpoint previously went dark for entire runs on several separate days, pricing under 1% of tickers while reporting success &mdash; breadth/sector/industry correctly refused to count those as sessions and fell behind, while index history (fetched differently) kept advancing, which is what caused different panels to show different "as of" dates with nothing explaining why. Today's close is now fetched via the same historical-EOD endpoint used everywhere else, and a run aborts loudly (committing nothing) if fewer than {config.MIN_DAILY_PRICE_COVERAGE:.0%} of tickers come back priced, rather than silently accepting a near-empty session.</p>
</div>
""".strip()


def _breadth_body(key):
    return f'<div class="card-grid" id="breadth-grid" data-keys="{key}"></div>'


def _sector_lookup_body():
    # What Stock Lookup already does for one ticker, done for a sector or
    # industry instead — search, step through sessions, its own rank history,
    # and (new here) which member stocks are actually driving it: highest
    # market cap, top gainers, top decliners, each its own colour. This is
    # what double-clicking an industry in Money Flows opens.
    return """
<div class="empty-note">Search any sector or industry, step through sessions, and see its own
rank history — plus which member stocks are actually driving it.</div>
<div class="mf-controls">
  <div class="tf-toggle" id="sl-kind"></div>
  <div class="search-wrap" style="position:relative">
    <input class="industry-search" id="sl-search" placeholder="Search any sector or industry…" autocomplete="off">
    <div class="search-dropdown" id="sl-dropdown"></div>
  </div>
  <button class="icon-btn" id="sl-prev" title="Previous session">&lsaquo;</button>
  <input type="date" id="sl-date">
  <button class="icon-btn" id="sl-next" title="Next session">&rsaquo;</button>
  <button class="icon-btn" id="sl-latest">Latest</button>
</div>
<div class="card">
  <div class="card-head">
    <div>
      <div class="card-title" id="sl-name" style="font-size:20px; font-weight:600; margin-bottom:0"></div>
      <div class="card-sub" id="sl-parent"></div>
    </div>
    <div style="text-align:right">
      <div class="card-value" id="sl-rank" style="font-size:26px"></div>
      <div class="card-sub" id="sl-rank-sub"></div>
    </div>
  </div>
  <div class="tmle-stats" id="sl-pcts" style="margin:12px 0"></div>
  <div class="chart-wrap"><canvas id="sl-rank-canvas"></canvas></div>
  <div id="sl-leader-groups" style="margin-top:14px"></div>
</div>
""".strip() + "\n" + _stock_pin_html()


def _signals_body():
    # Three signal types built out end to end, all computed server-side
    # straight from data already published (TMLE for breakout; each
    # ticker's own price file for earnings and cup — which is why those two
    # cover India and breakout doesn't: TMLE simply hasn't run there yet).
    # The short side stays "soon" until the long side has proven itself.
    return """
<div class="signals-shell">
  <div class="signals-rail" id="signals-rail">
    <div class="rail-h">Signal type</div>
    <div class="sig-item active" data-sig="breakout">
      <span class="sig-dot" style="background:var(--up)"></span>
      <span class="sig-label">Stage 4&rarr;1 reclaim</span>
      <span class="sig-count" id="sig-count-breakout">0</span>
    </div>
    <div class="sig-item" data-sig="earnings">
      <span class="sig-dot" style="background:var(--warn)"></span>
      <span class="sig-label">Earnings gap in an uptrend</span>
      <span class="sig-count" id="sig-count-earnings">0</span>
    </div>
    <div class="sig-item" data-sig="cup">
      <span class="sig-dot" style="background:var(--accent)"></span>
      <span class="sig-label">Cup formation</span>
      <span class="sig-count" id="sig-count-cup">0</span>
    </div>
    <div class="sig-item" data-sig="vcp">
      <span class="sig-dot" style="background:#8E5BD9"></span>
      <span class="sig-label">VCP</span>
      <span class="sig-count" id="sig-count-vcp">0</span>
    </div>
    <div class="sig-item" data-sig="breakdown">
      <span class="sig-dot" style="background:var(--down)"></span>
      <span class="sig-label">Short: rally into resistance</span>
      <span class="sig-count" id="sig-count-breakdown">0</span>
    </div>

    <div class="rail-h">Filter</div>
    <div class="filter-row">
      <label>Sector</label>
      <select class="filt-select" id="sig-sector-filter"><option value="">All sectors</option></select>
    </div>
    <div class="filter-row">
      <label>Industry</label>
      <select class="filt-select" id="sig-industry-filter"><option value="">All industries</option></select>
    </div>
    <div class="filter-row">
      <label>Min % change <b id="sig-chg-val">Any</b></label>
      <input type="range" id="sig-chg-slider" min="-20" max="20" step="1" value="-20">
    </div>

    <div class="rail-h">Liquidity floor</div>
    <div class="filter-row">
      <label>Min ADR <b id="sig-adr-val">2.0%</b></label>
      <input type="range" id="sig-adr-slider" min="0" max="8" step="0.5" value="2">
    </div>
    <div class="filter-row">
      <label>Min avg turnover <b id="sig-turn-val">$20M</b></label>
      <input type="range" id="sig-turn-slider" min="0" max="200" step="10" value="20">
    </div>
    <div class="filter-row">
      <label>Min market cap <b id="sig-mcap-val">$0B</b></label>
      <input type="range" id="sig-mcap-slider" min="0" max="500" step="5" value="0">
    </div>
    <div id="sig-type-filters"></div>
  </div>
  <div class="signals-main">
    <div id="signals-head">
      <h2 id="signals-title">Stage 2 breakout</h2>
      <div class="empty-note" id="signals-sub" style="margin:4px 0 0"></div>
    </div>
    <input class="industry-search" id="sig-search" placeholder="Search by ticker…" autocomplete="off"
      style="width:220px;margin:10px 0 0">
    <!-- Last 5 trading sessions, oldest to newest left to right, today on the
         right — click one or more to filter the feed to just those days;
         nothing selected (the default) shows everything in the window. This
         is what "This week's list" used to be a separate page for; folding
         it into the feed itself means a day is a FILTER, not a different
         view to switch to and back from. -->
    <div class="sig-daystrip" id="sig-daystrip"></div>
    <div class="dim" id="signals-count" style="margin:10px 0"></div>
    <div class="sig-feed" id="signals-feed"></div>
  </div>
</div>
""".strip() + "\n" + _stock_pin_html()


def _feedback_log_body():
    # This panel only works against /api/signal-feedback, which exists on
    # the local hub server and nowhere else -- there is nothing on the other
    # end of that call on the published GitHub Pages site, which is static
    # files with no backend at all. dashboard.js feature-detects this itself
    # (one failed fetch) rather than this page assuming either way, so the
    # exact same file works correctly in both places: full log locally, a
    # plain "not available here" message on the public link.
    return """
<div class="signals-shell" id="fb-shell">
  <div class="signals-main" style="grid-column:1/-1">
    <div id="fb-unavailable" class="empty-note" style="display:none">
      This log lives on the local hub's server (it writes to a file on disk), so it isn't reachable from
      a page served without one — including the published link. Open the local hub to rate signals and
      browse the log.
    </div>
    <div id="fb-available">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px">
        <div>
          <h2 style="margin:0">Feedback Log</h2>
          <div class="empty-note" style="margin:4px 0 0">
            Every good/bad rating from the Signals page lands here — one row per rated signal, editable
            any time. Nothing here changes which signals fire; it's the record a future pass would read
            from to actually do that.
          </div>
        </div>
        <div style="display:flex;gap:8px">
          <button class="icon-btn" id="fb-export-csv">&#8681; Export CSV</button>
          <button class="icon-btn" id="fb-export-json">&#8681; Export JSON</button>
        </div>
      </div>
      <div class="dim" id="fb-count" style="margin:14px 0 8px"></div>
      <div style="overflow-x:auto">
        <table class="fb-table">
          <thead><tr><th>Ticker</th><th>Market</th><th>Signal</th><th>Date</th><th>Verdict</th><th>Note</th><th></th></tr></thead>
          <tbody id="fb-body"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>
""".strip() + "\n" + _stock_pin_html()


def _watchlist_body():
    return """
<div class="signals-shell">
  <div class="signals-rail" id="wl-rail">
    <div class="rail-h">Watchlists</div>
    <div class="wl-picker" id="wl-picker"></div>
    <button class="icon-btn" id="wl-new-btn" style="width:100%">+ New watchlist</button>

    <div class="rail-h">Filter this list</div>
    <div class="filter-row">
      <label>Index</label>
      <select class="filt-select" id="wl-index-filter"><option value="">All indices</option></select>
    </div>
    <div class="filter-row">
      <label>Sector</label>
      <select class="filt-select" id="wl-sector-filter"><option value="">All sectors</option></select>
    </div>
    <div class="filter-row">
      <label>Industry</label>
      <select class="filt-select" id="wl-industry-filter"><option value="">All industries</option></select>
    </div>
    <div class="rail-h">Liquidity floor</div>
    <div class="filter-row">
      <label>Min ADR <b id="wl-adr-val">0.0%</b></label>
      <input type="range" id="wl-adr-slider" min="0" max="8" step="0.5" value="0">
    </div>
    <div class="filter-row">
      <label>Min avg turnover <b id="wl-turn-val">$0M</b></label>
      <input type="range" id="wl-turn-slider" min="0" max="200" step="10" value="0">
    </div>
    <div class="filter-row" style="margin-bottom:0">
      <label>Min market cap <b id="wl-mcap-val">$0B</b></label>
      <input type="range" id="wl-mcap-slider" min="0" max="500" step="5" value="0">
    </div>
  </div>
  <div class="signals-main">
    <div id="wl-head">
      <h2 id="wl-title">Default</h2>
      <div class="empty-note" style="margin:4px 0 0">Every name here keeps the full setup it was
        added with — not just the ticker. Add more from the Signals tab; switch, or start a new
        list, from the left.</div>
    </div>
    <div class="dim" id="wl-result-count" style="margin:10px 0"></div>
    <div class="sig-feed" id="wl-feed"></div>
  </div>
</div>
""".strip() + "\n" + _stock_pin_html()


def _breadth_internals_body():
    # Regime badge + one verdict sentence before the raw counts, the same
    # pattern Market Environment already uses well — computed client-side
    # from the same two daily series the Advance/Decline and New Highs/Lows
    # panels already publish, over whichever window is selected, rather than
    # a second copy of metrics/environment.py's fixed 10-day read.
    return """
<div class="bi-tabs" id="bi-tabs"></div>
<div id="bi-head"></div>
<div id="bi-root" hidden></div>
<div id="bi-overview">
<div class="empty-note">What advance/decline and new highs/lows are actually saying, read
over a window you choose — not just the raw counts.</div>
<div class="tf-toggle" id="bi-window"></div>
<div id="bi-badge"></div>
<div class="digest-verdict" id="bi-verdict" style="margin: 8px 0 16px"></div>
<div class="card-grid">
  <div class="card">
    <div class="card-title">Advance / Decline</div>
    <div class="card-value" id="bi-adv-val"></div>
    <div class="card-sub" id="bi-adv-sub"></div>
    <div class="chart-wrap"><canvas id="bi-adv-canvas"></canvas></div>
  </div>
  <div class="card">
    <div class="card-title">New Highs / Lows</div>
    <div class="card-value" id="bi-hilo-val"></div>
    <div class="card-sub" id="bi-hilo-sub"></div>
    <div class="chart-wrap"><canvas id="bi-hilo-canvas"></canvas></div>
  </div>
</div>
</div>
""".strip()


def _rank_body(name_label, table_id, drilldown_id, sort_key):
    return f"""
<div class="empty-note">Ranked by 20-trading-day performance (smoother than 1-day, which whipsaws on noise) — click a column to sort by it instead.</div>
<div class="table-wrap">
  <table id="{table_id}">
    <thead><tr>
      <th data-sort="{sort_key}">{name_label}</th>
      <th data-sort="chg_1d">1D %</th>
      <th data-sort="chg_5d">5D %</th>
      <th data-sort="chg_20d">20D %</th>
      <th data-sort="rank">Rank</th>
    </tr></thead>
    <tbody></tbody>
  </table>
</div>
<div class="drilldown" id="{drilldown_id}">
  <div class="drilldown-title"></div>
  <div class="tf-toggle" data-target="{drilldown_id}"></div>
  <div class="chart-wrap"><canvas id="{drilldown_id}-canvas"></canvas></div>
</div>
""".strip()


def _write_panel(country, filename, title, body_html, payload, generated_at,
                 needs_chartjs=False, needs_lightweight=False):
    payload = externalize_series(country, dict(payload or {}))
    payload["build"] = asset_version()
    # India's pages live in docs/in/, so they need "../" to reach the marker
    # at the docs root.
    payload["assetPrefix"] = asset_prefix(country)
    html = _ENV.get_template("panel.html.j2").render(
        title=title,
        generated_at=generated_at,
        body_html=body_html,
        data_json=json.dumps(payload, separators=(",", ":")),
        needs_chartjs=needs_chartjs,
        needs_lightweight=needs_lightweight,
        asset_prefix=asset_prefix(country),
        asset_version=asset_version(),
        country_links=country_links(country, filename),
        country_label=config.COUNTRIES[country]["label"],
        country_flag=flags.flag(country),
    )
    out_dir = config.docs_dir(country)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, filename)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


def sector_member_counts(country):
    """{sector: how many breadth-universe members it has}.

    Needed because a raw count of new highs rewards the biggest sector by
    membership rather than the strongest one. Finance is 348 of 1,500 US names,
    so it tops a raw count on an average day without leading anything. Dividing
    by these weights turns "most highs" into "most highs relative to its size",
    which is the question actually being asked.

    Counted over the BREADTH universe (the 1,500 names the highs and lows are
    measured across), not the full classified list — the classification covers
    every priced name, and dividing a breadth share by a whole-market weight
    understates every sector's true concentration.
    """
    path = os.path.join(config.data_dir(country), "breadth_sector_members.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    # Fallback for a country whose pipeline has not written the file yet.
    counts = {}
    for tags in _load_classification(country).values():
        if tags and tags[0]:
            counts[tags[0]] = counts.get(tags[0], 0) + 1
    return counts


def render_panel(country, filename, title, body_html, data_keys, series, generated_at,
                 chart_lib="chartjs", extra=None):
    """Renders one standalone single-panel page, embedding only `data_keys`
    from the full series set (keeps individual embed pages lightweight).

    `chart_lib` decides which charting library the page loads — index panels
    need lightweight-charts for HLC bars, everything else needs Chart.js.
    Loading only the one in use keeps a 12KB breadth panel from pulling in
    370KB of unused JavaScript, which matters inside a Notion embed."""
    payload = {
        "generated_at": generated_at,
        "country": country,
        "indexLabels": index_labels(country),
        "series": {k: series.get(k, []) for k in data_keys},
    }
    payload.update(extra or {})
    return _write_panel(
        country, filename, title, body_html, payload, generated_at,
        needs_chartjs=(chart_lib in ("chartjs", "both")),
        needs_lightweight=(chart_lib in ("lightweight", "both")),
    )


def write_build_marker():
    """A 30-byte file naming the current build.

    Notion embeds each panel in a cross-origin iframe, and a hard refresh of
    the Notion page does not reliably revalidate those. After a structural
    change the embed can sit on a stale copy indefinitely — which is exactly
    what happened when the replay history went from one year to six: the page
    was correct on Pages and the embed still showed the old date range.

    So each page checks this file on load and reloads itself once if the build
    it was rendered against is no longer current. Deliberately fetched with a
    timestamp so this one request can never itself be cached.
    """
    path = os.path.join(config.DOCS_DIR, "build.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"build": asset_version()}, f)
    return path


def render_all_panels(country):
    """Generates one standalone page per index/sector/industry/breadth panel,
    so each can be embedded separately (e.g. in Notion) instead of only as
    part of the single combined dashboard. Returns the list of paths written."""
    cfg = config.COUNTRIES[country]
    os.makedirs(config.docs_dir(country), exist_ok=True)
    series = load_all_series(country)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    paths = []

    # Breadth Internals drill-down: which stocks sit behind every count (fetched by the page on demand).
    names_src = os.path.join(config.data_dir(country), "breadth_internals_names.json")
    if os.path.exists(names_src):
        import shutil
        shutil.copyfile(names_src, os.path.join(config.docs_dir(country), "bi_names.json"))

    paths.append(render_panel(
        country, "panel-summary.html", "Market Environment", _summary_body(),
        ["environment"], series, generated_at,
    ))

    # The replay page carries its own compacted payload rather than the raw
    # per-metric series, so it is built directly instead of via render_panel.
    paths.append(_write_panel(
        country, "panel-replay.html", "Market Replay", _replay_body(),
        build_replay_payload(country, series, generated_at), generated_at,
    ))

    # Stock context page. Carries only the classification map; each ticker's
    # prices are fetched on demand from <docs>/tickers/.
    paths.append(_write_panel(
        country, "panel-stock.html", "Stock Context", _stock_body(),
        {
            "generated_at": generated_at,
            "country": country,
            "classification": _load_classification(country),
            "tickerDir": config.TICKER_DIR_NAME,
            "indexLabels": index_labels(country),
            "benchmarkKeys": cfg["largecap_keys"],
            "accdist": _read_accdist(country, "accdist_stocks.json"),
        },
        generated_at, needs_lightweight=True,
    ))

    acc_idx = _read_accdist(country, "accdist_index.json")
    if acc_idx:
        paths.append(render_panel(
            country, "panel-distribution.html", "Distribution Days", _distribution_body(), [],
            series, generated_at, extra={"accIndex": acc_idx}, chart_lib="lightweight",
        ))

    for key, label in index_labels(country).items():
        filename = f"panel-{key.replace('_', '-')}.html"
        paths.append(render_panel(country, filename, label, _index_body(key),
                                  [key], series, generated_at, chart_lib="lightweight",
                                  extra={"indexTickers": index_tickers(country)}))

    paths.append(render_panel(
        country, "panel-sectors.html", "Sector Performance",
        _rank_body("Sector", "sector-table", "sector-drilldown", "sector"),
        ["sector_ranks"], series, generated_at,
    ))
    paths.append(render_panel(
        country, "panel-industries.html", "Industry Performance",
        _rank_body("Industry", "industry-table", "industry-drilldown", "industry"),
        ["industry_ranks"], series, generated_at,
    ))

    quotes_path = os.path.join(config.data_dir(country), "hilo_quotes.json")
    quotes = {}
    if os.path.exists(quotes_path):
        with open(quotes_path, encoding="utf-8") as f:
            quotes = json.load(f)
    paths.append(_write_panel(
        country, "panel-sector-lookup.html", "Sector & Industry Lookup",
        _sector_lookup_body(),
        dict(sectorRanks=series.get("sector_ranks", []), industryRanks=series.get("industry_ranks", []),
             classification=_load_classification(country), quotes=quotes,
             generated_at=generated_at, country=country,
             tickerDir=config.TICKER_DIR_NAME,
             tmleDir="tmle" if cfg.get("run_tmle") else None),
        generated_at, needs_chartjs=True, needs_lightweight=True,
    ))

    mf_extra = dict(_screener_payload(country))
    if cfg.get("run_tmle"):
        # Optional — only US has TMLE scores. The pin fetches this per
        # ticker and simply skips the stage/verdict section if the request
        # 404s, same graceful-degrade as everywhere else TMLE is optional.
        mf_extra["tmleDir"] = "tmle"
    paths.append(render_panel(
        country, "panel-groups.html", "Money Flows",
        _moneyflows_body(), ["industry_ranks"], series, generated_at,
        extra=mf_extra, chart_lib="both",
    ))

    paths.append(render_panel(
        country, "panel-screener.html", "New Highs & Lows Screener",
        _screener_body(), [], series, generated_at,
        extra=_screener_payload(country), chart_lib="both",
    ))

    sig_extra = dict(_screener_payload(country))
    sig_extra["country"] = country
    scanned, sig_hist = _scan_price_setups(country)
    breakout_signals = scanned["breakout"]
    earnings_signals = _compute_earnings_signals(country)
    cup_signals = _compute_cup_signals(country)
    vcp_signals, breakdown_signals = scanned["vcp"], scanned["breakdown"]
    _attach_stage(country, (breakout_signals, earnings_signals, cup_signals, vcp_signals, breakdown_signals))
    sig_extra["signals"] = breakout_signals
    sig_extra["earningsSignals"] = earnings_signals
    sig_extra["cupSignals"] = cup_signals
    sig_extra["vcpSignals"] = vcp_signals
    sig_extra["breakdownSignals"] = breakdown_signals
    # New highs and EMA bounces (src/trend_scans.py): trend screens rather than one trigger day, so they are
    # not part of the dated signals log.
    try:
        import trend_scans
        trend = trend_scans.scan(country)
    except Exception as error:
        print(f"  trend scans failed: {error}")
        trend = {"highs": [], "bounce": []}
    sig_extra["highsSignals"] = trend["highs"]
    sig_extra["bounceSignals"] = trend["bounce"]
    # IPOs screen (src/ipo_scan.py), India only for now
    try:
        import ipo_scan
        ipo = ipo_scan.scan(country)
    except Exception as error:
        print(f"  ipo scan failed: {error}")
        ipo = {"rows": [], "index": []}
    sig_extra["ipoSignals"] = ipo["rows"]
    sig_extra["ipoIndex"] = ipo["index"]
    sig_extra["ipoHidden"] = ipo.get("hidden") or {}
    sig_lists = {"breakout": breakout_signals, "earnings": earnings_signals, "cup": cup_signals,
                 "vcp": vcp_signals, "breakdown": breakdown_signals}
    if cfg.get("run_tmle"):
        sig_extra["tmleDir"] = "tmle"
    env_rows = series.get("environment") or []
    as_of = env_rows[-1]["date"] if env_rows else None
    # dated by the ticker files the scans just read, which can be a session ahead of the environment series
    sig_extra["signalsLog"] = _update_signals_log(country, max(sig_hist) if sig_hist else as_of, sig_lists, sig_hist)
    seen_syms = {x["sym"] for lst in sig_lists.values() for x in lst}
    for day in sig_extra["signalsLog"]:
        for typ in SIGNAL_TYPES:
            seen_syms.update(day.get(typ) or [])
    seen_syms.update(x["sym"] for x in sig_extra["bounceSignals"])
    seen_syms.update(x["sym"] for x in sig_extra["highsSignals"] if x["seg"] != "near")
    sig_extra["signalProfiles"] = _signal_profiles(country, seen_syms)
    paths.append(_write_panel(
        country, "panel-signals.html", "Signals",
        _signals_body(), sig_extra, generated_at,
        needs_chartjs=True, needs_lightweight=True,
    ))

    wl_extra = dict(_screener_payload(country))
    wl_extra["country"] = country
    if cfg.get("run_tmle"):
        wl_extra["tmleDir"] = "tmle"
    paths.append(_write_panel(
        country, "panel-watchlist.html", "Watchlist",
        _watchlist_body(), wl_extra, generated_at,
        needs_chartjs=True, needs_lightweight=True,
    ))

    fb_extra = dict(_screener_payload(country))
    fb_extra["country"] = country
    paths.append(_write_panel(
        country, "panel-feedback-log.html", "Feedback Log",
        _feedback_log_body(), fb_extra, generated_at,
        needs_chartjs=False, needs_lightweight=True,
    ))

    bi_extra = {}
    bi_path = os.path.join(config.data_dir(country), "breadth_internals.json")
    if os.path.exists(bi_path):
        with open(bi_path, encoding="utf-8") as f:
            bi_extra["breadthInternals"] = json.load(f)
    paths.append(render_panel(
        country, "panel-breadth-internals.html", "Breadth Internals",
        _breadth_internals_body(), ["breadth_adv_decl", "breadth_new_hilo"],
        series, generated_at, extra=bi_extra, chart_lib="both",
    ))

    members = sector_member_counts(country)
    for key, label in BREADTH_LABELS.items():
        filename = f"panel-{key.replace('_', '-')}.html"
        # Only the highs/lows counts panel needs the sector weights, and it is
        # the one panel that would mislead without them.
        extra = {"sectorMembers": members} if key == "breadth_hilo_counts" else None
        paths.append(render_panel(country, filename, label, _breadth_body(key),
                                  [key], series, generated_at, extra=extra))

    if cfg.get("run_tmle"):
        paths.extend(render_tmle_panels(country, generated_at))

    paths.append(render_panel(
        country, "panel-architecture.html", "System Architecture",
        _architecture_body(country), [], series, generated_at,
    ))

    paths.append(_write_panel(
        country, "panel-freshness.html", "Data Freshness",
        _freshness_body(), {"country": country}, generated_at,
    ))

    return paths


def render_tmle_panels(country, generated_at):
    """The three leader-engine pages. Built only where TMLE runs."""
    import tmle.config as tmle_config

    tmle_data = _tmle_latest(country)
    factor_meta = {
        key: {"label": tmle_config.FACTOR_LABELS[key], "blurb": tmle_config.FACTOR_BLURBS[key]}
        for key in tmle_config.ACTIVE_FACTORS
    }
    common = {
        "generated_at": generated_at,
        "country": country,
        "asOf": tmle_data["date"],
        "factorMeta": factor_meta,
        "maxDrawdown": tmle_config.MAX_ACTIONABLE_DRAWDOWN,
        "tickerDir": config.TICKER_DIR_NAME,
    }

    # The leaders page now embeds the same score/chart panel the standalone
    # "Leader Score" page shows, so it needs that panel's data too:
    # classification (industry/sector for the header), tmleDir (where its
    # per-ticker score history is fetched from), and scored (the autocomplete
    # list plus what a click is validated against). scored has to include
    # BOTH leaders and broken names -- a broken name still has a real score
    # history (that's the whole point of the Broken tab), so excluding it
    # here just meant clicking one silently did nothing: the Stock Context
    # panel's Sync subscriber checked `scored.indexOf(ticker) !== -1` before
    # even trying to fetch, so a broken ticker never got past that guard.
    scored_tickers = [item["ticker"] for item in tmle_data["leaders"] + tmle_data["broken"]]
    paths = []
    paths.append(_write_panel(
        country, "panel-tmle-leaders.html", "Market Leaders", _tmle_leaders_body(),
        dict(common, leaders=tmle_data["leaders"], broken=tmle_data["broken"],
             counts=tmle_data["counts"], classification=_load_classification(country),
             tmleDir="tmle", scored=scored_tickers),
        generated_at, needs_chartjs=True, needs_lightweight=True,
    ))
    paths.append(_write_panel(
        country, "panel-tmle-emerging.html", "Emerging Leaders", _tmle_emerging_body(),
        dict(common, emerging=tmle_data["emerging"]), generated_at,
    ))
    paths.append(_write_panel(
        country, "panel-tmle-stock.html", "Leader Score", _tmle_stock_body(),
        dict(common, classification=_load_classification(country),
             tmleDir="tmle", scored=scored_tickers),
        generated_at, needs_chartjs=True, needs_lightweight=True,
    ))
    return paths


def render_country(country):
    dashboard = render_dashboard(country)
    panels = render_all_panels(country)
    return dashboard, panels


if __name__ == "__main__":
    for code in config.COUNTRIES:
        dashboard, panels = render_country(code)
        print(f"{code}: {dashboard} + {len(panels)} panel pages")
    print(f"build marker: {write_build_marker()}")
