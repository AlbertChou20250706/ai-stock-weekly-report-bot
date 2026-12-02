"""Fetch weekly market data and write it as structured JSON for generate_report.py."""

import json
import math
import pathlib

import yfinance as yf

from twse_institutional import fetch_institutional_flow_range

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
WATCHLIST_PATH = BASE_DIR / "config" / "watchlist.json"
OUTPUT_PATH = BASE_DIR / "data" / "latest.json"

WEEK_TRADING_DAYS = 5

# How many consecutive trailing NaN-Close rows we'll silently trim before treating it
# as a real data-feed gap instead of "today's close hasn't settled yet". A generous
# margin for a long weekend/holiday (at most 1-2 rows in practice) -- not a knob to
# raise casually. Found the hard way (2026-11, in the sibling stock-committee-bot repo
# that shares this same code pattern): yfinance/Yahoo went on returning NaN Close for
# TWSE tickers for *weeks*, and an unbounded version of this loop kept trimming all the
# way back to the last genuinely valid row and silently reported that weeks-old data as
# current, because enough rows were still left to pass the length check below. Never
# again: past this bound, fail loudly instead.
MAX_UNSETTLED_TRIM = 3


def fetch_history(symbol: str):
    # period="Nd" counts calendar days, not trading days — querying on a
    # weekend or right after a holiday can silently return more (or fewer)
    # trading rows than intended (e.g. a Sunday query reaching back to the
    # week before last instead of just last week). Fetch a generous
    # calendar buffer instead and explicitly slice to exactly one trading
    # week below, so the window is stable no matter what day/time this runs.
    history = yf.Ticker(symbol).history(period="1mo")
    # Yahoo's feed settles the official EOD close for TW-listed ETFs (0050,
    # 00935, ...) later than for individual stocks — the most recent
    # session can already appear as a row with Open filled in but Close
    # still NaN. Drop any such not-yet-settled trailing rows and fall back
    # to the last settled day, instead of discarding the whole ticker (which
    # would silently drop an ETF must-watch slot just because today's close
    # hasn't posted yet).
    trimmed = 0
    while not history.empty and not math.isfinite(history["Close"].iloc[-1]):
        history = history.iloc[:-1]
        trimmed += 1
        if trimmed > MAX_UNSETTLED_TRIM:
            raise RuntimeError(
                f"price feed for {symbol} has more than {MAX_UNSETTLED_TRIM} consecutive "
                "unsettled/NaN trailing Close rows -- this looks like a real data-feed "
                "gap (e.g. yfinance/Yahoo not returning recent TWSE data), not just "
                "today's close not having settled yet. Refusing to silently fall back "
                "to older data; see the version history note above this constant."
            )
    if history.empty or len(history) < WEEK_TRADING_DAYS:
        raise RuntimeError(f"no usable price history for {symbol}")
    return history.tail(WEEK_TRADING_DAYS)


def summarize_weekly_change(symbol: str, history) -> dict:
    first_open = float(history["Open"].iloc[0])
    last_close = float(history["Close"].iloc[-1])
    # yfinance can return NaN for a single row (data-provider gap) without
    # raising anything — NaN silently survives the arithmetic below and, once
    # JSON-serialized as a bare `NaN` token, reads to the model like a missing
    # value, which it then renders as literal "NA" in the report. Treat it as
    # the same failure as no usable history at all, not a value to pass on.
    if not (math.isfinite(first_open) and math.isfinite(last_close)):
        raise RuntimeError(f"non-finite price data for {symbol} (open={first_open}, close={last_close})")
    change_pct = (last_close - first_open) / first_open * 100

    return {
        # LINE auto-linkifies "NNNN.TW" as if it were a domain name (.TW is a
        # real ccTLD), turning stock codes into broken clickable links in the
        # message. Strip the yfinance suffix for display; it's only needed
        # for the API call above.
        "symbol": symbol.removesuffix(".TW").removesuffix(".TWO"),
        "date_start": history.index[0].strftime("%Y-%m-%d"),
        "date_end": history.index[-1].strftime("%Y-%m-%d"),
        "open": round(first_open, 2),
        "close": round(last_close, 2),
        "change_pct": round(change_pct, 2),
    }


def main() -> None:
    watchlist = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))

    index_history = fetch_history(watchlist["index"]["symbol"])
    index_data = summarize_weekly_change(watchlist["index"]["symbol"], index_history)
    index_data["name"] = watchlist["index"]["name"]

    must_watch = []
    ranked_pool = []
    for entry in watchlist["watchlist"]:
        try:
            history = fetch_history(entry["symbol"])
            data = summarize_weekly_change(entry["symbol"], history)
        except RuntimeError as exc:
            print(f"warning: skipping {entry['symbol']}: {exc}")
            continue
        data["name"] = entry["name"]
        if entry.get("category") == "must_watch":
            # Institutional flow is published per trading day, never as a
            # weekly aggregate, so sum the actual trading days this report's
            # price change covers (history.index) rather than taking just
            # the latest single day, which would be an unrepresentative
            # one-day snapshot rather than "this week's" institutional flow.
            trading_dates = [d.strftime("%Y-%m-%d") for d in history.index]
            data["institutional"] = fetch_institutional_flow_range(data["symbol"], trading_dates)
            must_watch.append(data)
        else:
            ranked_pool.append(data)

    ranked_sorted = sorted(ranked_pool, key=lambda e: e["change_pct"], reverse=True)

    result = {
        "date_range": {
            "start": index_data["date_start"],
            "end": index_data["date_end"],
        },
        "index": index_data,
        "must_watch": must_watch,
        "top_gainers": ranked_sorted[:5],
        "top_losers": list(reversed(ranked_sorted[-5:])),
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"wrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
