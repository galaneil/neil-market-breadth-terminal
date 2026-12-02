"""Fill in India's latest session from TradingView when Yahoo has not posted it yet.

Yahoo's .NS daily bars arrive late -- on 2026-11-30 the 23:52 UTC run still had no Nov 30 bar for ~990 of ~1,000 names,
and on Dec 1 there was still no Dec 1 bar hours after the close -- so every India run reported a session or two behind.
TradingView's screener has the day's final open/high/low/close/volume minutes after the close, for every NSE stock in
one call, and the pipeline already uses that screener for India's classification.

The latest completed session is the IST trading day whose 15:30 close has passed (weekends skipped). A holiday is
recognised by TradingView still showing the previous session's bar: if its bar matches the last stored row, nothing
is added. Only that one session is filled; Yahoo's own row replaces it on a later run (newer rows win in the store).
"""
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def last_session_date(now=None):
    """ISO date of the latest NSE session whose close (15:30 IST) has passed, weekends skipped."""
    t = (now or datetime.now(timezone.utc)).astimezone(IST)
    d = t.date()
    if (t.hour, t.minute) < (15, 40):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


class Filler:
    """Holds one TradingView snapshot of NSE daily bars and splices the latest session into Yahoo rows."""

    def __init__(self, log=print, now=None):
        self.session = last_session_date(now)
        self.log = log
        self.bars = None
        self.filled = 0

    def _load(self):
        if self.bars is not None:
            return
        self.bars = {}
        try:
            from tradingview_screener import Query, col
            _, df = (Query().set_markets("india").select("name", "open", "high", "low", "close", "volume")
                     .where(col("exchange") == "NSE").limit(10000).get_scanner_data())
            for _, r in df.iterrows():
                if r["close"] == r["close"] and r["open"] == r["open"]:
                    self.bars[r["name"]] = {"open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                                            "close": float(r["close"]), "volume": float(r["volume"]) if r["volume"] == r["volume"] else None}
            self.log(f"IN: TradingView snapshot for {self.session}: {len(self.bars)} NSE bars")
        except Exception as error:
            self.log(f"IN: TradingView fill unavailable ({error}); keeping Yahoo's rows as they are")

    def apply(self, symbol, rows):
        """rows: newest-first [{date, open, high, low, close, volume}] for a Yahoo symbol ('RELIANCE.NS' or 'RELIANCE')."""
        name = symbol[:-3] if symbol.endswith(".NS") else symbol
        if rows and rows[0].get("date", "") >= self.session:
            return rows
        self._load()
        b = self.bars.get(name)
        if not b:
            return rows
        if rows:
            last = rows[0]
            same = all(last.get(k) is not None and abs(float(last[k]) - b[k]) <= max(0.011, abs(b[k]) * 1e-4) for k in ("open", "high", "low", "close"))
            if same:                  # TradingView still shows the last stored session: a holiday, nothing new
                return rows
        self.filled += 1
        return [dict(b, date=self.session)] + list(rows)
