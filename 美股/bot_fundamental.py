import os
import json
import time

try:
    import yfinance as yf
except ImportError:
    yf = None

STOCK_UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "AVGO", "ORCL", "AMD",
    "ADBE", "CRM", "INTC", "QCOM", "TXN", "AMAT", "MU", "LRCX", "KLAC", "ADI",
    "INTU", "NOW", "PANW", "CRWD", "ZS", "NET", "DDOG", "SNOW", "PLTR", "MDB",
    "JPM", "BAC", "GS", "MS", "V", "MA", "PYPL", "SQ", "COIN", "AXP",
    "UNH", "JNJ", "PFE", "MRK", "ABBV", "LLY", "TMO", "DHR", "ISRG", "VRTX",
    "COST", "WMT", "HD", "NKE", "SBUX", "MCD", "LOW", "TGT", "DIS", "UBER",
    "CAT", "DE", "BA", "GE", "LMT", "RTX", "HON", "UPS", "UNP", "NSC",
    "XOM", "CVX", "COP", "EOG", "SLB", "OXY", "PXD", "DVN", "HAL", "MPC",
    "NFLX", "SPOT", "RBLX", "DKNG", "ABNB", "SNAP", "PINS", "TTD", "ROKU", "ZM",
    "SHOP", "MELI", "NU", "DASH", "TEAM", "WDAY", "SNPS", "CDNS", "ANET", "SMCI",
]


def _load_config():
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


_sector_cache = {}
_earnings_cache = {}


def get_sector(symbol):
    """Best-effort sector lookup, cached for the process lifetime. Returns the
    sector string or None. Used for concentration limits, so a miss (None) just
    means 'don't constrain by sector for this name'."""
    if symbol in _sector_cache:
        return _sector_cache[symbol]
    sector = None
    try:
        info = get_fundamental_info(symbol)
        if isinstance(info, dict) and not info.get("error"):
            sector = info.get("sector")
    except Exception:
        sector = None
    _sector_cache[symbol] = sector
    return sector


def days_to_earnings(symbol):
    """Days until the next scheduled earnings date (>=0), or None if unknown /
    none upcoming. yfinance's calendar shape varies by version, so this is
    deliberately defensive — any problem returns None (no blackout)."""
    if yf is None:
        return None
    if symbol in _earnings_cache:
        return _earnings_cache[symbol]

    from datetime import date
    result = None
    try:
        cal = yf.Ticker(symbol).calendar
        dates = None
        if isinstance(cal, dict):
            dates = cal.get("Earnings Date")
        if dates is not None:
            if not isinstance(dates, (list, tuple)):
                dates = [dates]
            today = date.today()
            future = []
            for d in dates:
                try:
                    dd = d.date() if hasattr(d, "date") else d
                    delta = (dd - today).days
                    if delta >= 0:
                        future.append(delta)
                except Exception:
                    pass
            if future:
                result = min(future)
    except Exception:
        result = None

    _earnings_cache[symbol] = result
    return result


def get_fundamental_info(symbol):
    if yf is None:
        return {"error": "yfinance not installed. Run: pip install yfinance"}

    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info
        if not info or info.get("trailingPegRatio") is None and info.get("marketCap") is None:
            return {"error": f"No data for {symbol}"}

        return {
            "symbol": symbol,
            "name": info.get("shortName") or info.get("longName", symbol),
            "sector": info.get("sector", "N/A"),
            "industry": info.get("industry", "N/A"),
            "market_cap": info.get("marketCap"),
            "pe_ratio": info.get("trailingPE"),
            "forward_pe": info.get("forwardPE"),
            "revenue_growth": info.get("revenueGrowth"),
            "earnings_growth": info.get("earningsGrowth"),
            "earnings_quarterly_growth": info.get("earningsQuarterlyGrowth"),
            "profit_margin": info.get("profitMargins"),
            "roe": info.get("returnOnEquity"),
            "debt_to_equity": info.get("debtToEquity"),
            "institutional_ownership": info.get("heldPercentInstitutions"),
            "short_ratio": info.get("shortRatio"),
            "analyst_rating": info.get("recommendationKey"),
            "analyst_mean_target": info.get("targetMeanPrice"),
            "current_price": info.get("currentPrice") or info.get("regularMarketPrice"),
            "fifty_day_avg": info.get("fiftyDayAverage"),
            "two_hundred_day_avg": info.get("twoHundredDayAverage"),
            "beta": info.get("beta"),
        }
    except Exception as e:
        return {"symbol": symbol, "error": str(e)}


def check_eps_growth(info):
    eps_growth = info.get("earnings_quarterly_growth") or info.get("earnings_growth")
    if eps_growth is None:
        return None
    return eps_growth


def check_revenue_growth(info):
    rev_growth = info.get("revenue_growth")
    if rev_growth is None:
        return None
    return rev_growth


def check_institutional_ownership(info):
    inst_pct = info.get("institutional_ownership")
    if inst_pct is None:
        return None
    return inst_pct


def check_profitability(info):
    margin = info.get("profit_margin")
    roe = info.get("roe")
    score = 0
    if margin is not None and margin > 0.10:
        score += 1
    if roe is not None and roe > 0.15:
        score += 1
    return score


def score_stock(info):
    eps_growth = check_eps_growth(info)
    rev_growth = check_revenue_growth(info)
    inst_pct = check_institutional_ownership(info)
    profitability = check_profitability(info)

    eps_ok = eps_growth is not None and eps_growth >= 0.20
    rev_ok = rev_growth is not None and rev_growth >= 0.20
    inst_ok = inst_pct is not None and inst_pct >= 0.50

    score = 0
    if eps_ok:
        score += 3
    if rev_ok:
        score += 3
    if inst_ok:
        score += 2
    score += profitability

    analyst_rating = info.get("analyst_rating")
    if analyst_rating in ("buy", "strong_buy"):
        score += 1

    details = {
        "eps_growth": round(eps_growth * 100, 1) if eps_growth is not None else None,
        "revenue_growth": round(rev_growth * 100, 1) if rev_growth is not None else None,
        "inst_ownership": round(inst_pct * 100, 1) if inst_pct is not None else None,
        "profit_margin": round(info.get("profit_margin", 0) * 100, 1) if info.get("profit_margin") else None,
        "roe": round(info.get("roe", 0) * 100, 1) if info.get("roe") else None,
        "analyst": analyst_rating,
        "eps_ok": eps_ok,
        "rev_ok": rev_ok,
        "inst_ok": inst_ok,
        "score": score,
    }
    return details


def screen_stocks(symbols=None, min_score=6, verbose=True):
    if yf is None:
        print("ERROR: yfinance not installed. Run: pip install yfinance")
        return []

    if symbols is None:
        symbols = STOCK_UNIVERSE

    config = _load_config()
    min_score = config.get("fundamental_min_score", min_score)

    if verbose:
        print(f"\nScreening {len(symbols)} stocks for fundamental strength...")
        print(f"Minimum score: {min_score} (EPS>20%: +3, Rev>20%: +3, Inst>50%: +2, Profit: +2, Analyst: +1)")
        print(f"{'Symbol':8s} {'EPS Gr%':>8s} {'Rev Gr%':>8s} {'Inst%':>7s} {'Margin%':>8s} {'Score':>6s}  {'Name'}")
        print("-" * 90)

    results = []
    errors = 0

    for i, symbol in enumerate(symbols):
        if verbose and i > 0 and i % 10 == 0:
            print(f"  ... {i}/{len(symbols)} scanned, {len(results)} qualified (errors: {errors})")

        info = get_fundamental_info(symbol)
        if info.get("error"):
            errors += 1
            continue

        score_detail = score_stock(info)
        total = score_detail["score"]

        if total >= min_score:
            results.append({
                "symbol": symbol,
                "name": info.get("name", symbol),
                "sector": info.get("sector", "N/A"),
                "industry": info.get("industry", "N/A"),
                "market_cap": info.get("market_cap"),
                "price": info.get("current_price"),
                "details": score_detail,
            })

            if verbose:
                eps_str = f"{score_detail['eps_growth']:+.1f}%" if score_detail['eps_growth'] is not None else "N/A"
                rev_str = f"{score_detail['revenue_growth']:+.1f}%" if score_detail['revenue_growth'] is not None else "N/A"
                inst_str = f"{score_detail['inst_ownership']:.1f}%" if score_detail['inst_ownership'] is not None else "N/A"
                margin_str = f"{score_detail['profit_margin']:.1f}%" if score_detail['profit_margin'] is not None else "N/A"
                print(f"{symbol:8s} {eps_str:>8s} {rev_str:>8s} {inst_str:>7s} {margin_str:>8s} {total:>5d}  {info.get('name', symbol)[:30]}")

        time.sleep(0.15)

    results.sort(key=lambda r: r["details"]["score"], reverse=True)

    if verbose:
        print(f"\n{'=' * 60}")
        print(f"  SCREEN COMPLETE: {len(results)} stocks qualified out of {len(symbols)}")
        if results:
            print(f"\n  Top Picks:")
            for rank, r in enumerate(results[:15], 1):
                d = r["details"]
                eps_str = f"EPS:{d['eps_growth']:+.1f}%" if d['eps_growth'] is not None else ""
                rev_str = f"Rev:{d['revenue_growth']:+.1f}%" if d['revenue_growth'] is not None else ""
                print(f"  {rank:2d}. {r['symbol']:6s}  Score:{d['score']:d}  {eps_str}  {rev_str}  {r['name'][:30]}")
        print(f"{'=' * 60}")

    return results


def update_watchlist_from_screen(results, max_symbols=10):
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")
    config = _load_config()

    top_symbols = [r["symbol"] for r in results[:max_symbols]]
    config["watchlist"] = top_symbols
    config["last_screen_date"] = time.strftime("%Y-%m-%d")

    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4, ensure_ascii=False)

    print(f"\n  Watchlist updated: {', '.join(top_symbols)}")
    return top_symbols


def add_custom_stocks(symbols, universe=None):
    if universe is None:
        universe = STOCK_UNIVERSE
    added = []
    for s in symbols:
        s = s.upper().strip()
        if s and s not in universe:
            universe.append(s)
            added.append(s)
    return added


if __name__ == "__main__":
    results = screen_stocks(STOCK_UNIVERSE[:30], min_score=4)
    if results:
        update_watchlist_from_screen(results, max_symbols=10)