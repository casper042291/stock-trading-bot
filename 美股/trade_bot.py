import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

from bot_ta import analyze_technicals, check_market_trend
from bot_news import analyze_sentiment, detect_sentiment_divergence
from bot_risk import (
    calculate_stop_loss, calculate_position_size, calculate_layers, load_config,
    should_exit_position, update_trailing_stop, calculate_absolute_stop,
    calculate_stop_loss_short, calculate_absolute_stop_short,
    should_exit_short_position, update_trailing_stop_short,
)
from bot_fundamental import (
    screen_stocks, update_watchlist_from_screen, STOCK_UNIVERSE,
    get_sector, days_to_earnings,
)

ORDER_URL = "https://paper-api.alpaca.markets/v2"
API_KEY = os.environ["APCA_API_KEY_ID"]
API_SECRET = os.environ["APCA_API_SECRET_KEY"]
HEADERS = {"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "bot_config.json")
STATE_PATH = os.path.join(BASE_DIR, "bot_state.json")
DRYRUN_STATE_PATH = os.path.join(BASE_DIR, "bot_state.dryrun.json")
LOG_PATH = os.path.join(BASE_DIR, "bot_run.log")


def log_line(msg):
    """(#17) Append a timestamped line to bot_run.log so a crashed/exited run
    leaves a trail. Best-effort — never let logging break trading."""
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{ts}Z | {msg}\n")
    except Exception:
        pass

# save_state / load_state read+write this path. cmd_run/cmd_scan point it at a
# throwaway dry-run file (seeded from the live state) so simulated runs never
# mutate the real bot_state.json that live trading depends on.
ACTIVE_STATE_PATH = STATE_PATH


def set_state_mode(dry_run):
    """Select which state file is active. In dry-run, (re)seed a separate file
    from the live state so simulations start from reality but stay isolated."""
    global ACTIVE_STATE_PATH
    if dry_run:
        try:
            if os.path.exists(STATE_PATH):
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    live = f.read()
                with open(DRYRUN_STATE_PATH, "w", encoding="utf-8") as f:
                    f.write(live)
        except Exception:
            pass
        ACTIVE_STATE_PATH = DRYRUN_STATE_PATH
    else:
        ACTIVE_STATE_PATH = STATE_PATH

_api_session = None


def _session():
    global _api_session
    if _api_session is None:
        _api_session = requests.Session()
        _api_session.headers.update(HEADERS)
    return _api_session


def _get(url):
    try:
        r = _session().get(url, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"error": str(e)}


def _post(url, payload):
    try:
        r = _session().post(url, json=payload, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"error": str(e)}


def get_clock():
    return _get(f"{ORDER_URL}/clock")


def get_account():
    return _get(f"{ORDER_URL}/account")


def get_position(symbol):
    r = _session().get(f"{ORDER_URL}/positions/{symbol}", timeout=10)
    if r.status_code == 200:
        return r.json()
    return None


def get_all_positions():
    try:
        r = _session().get(f"{ORDER_URL}/positions", timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception:
        return []


def place_market_order(symbol, qty, side="buy", client_order_id=None):
    payload = {
        "symbol": symbol,
        "qty": str(qty),
        "side": side,
        "type": "market",
        "time_in_force": "day",
    }
    if client_order_id:
        payload["client_order_id"] = client_order_id
    return _post(f"{ORDER_URL}/orders", payload)


def place_entry_with_stop(symbol, qty, side, stop_price, limit_price=None, client_order_id=None):
    """OTO (one-triggers-other): an entry that, once filled, leaves a resting
    stop order at the broker so the stop is enforced server-side 24/7 — it
    survives the script being off, asleep, or crashed. `side` is the ENTRY side
    ('buy' for a long, 'sell' for a short); Alpaca auto-sets the stop leg to the
    opposite side. TIF is gtc so the stop persists across days.

    If `limit_price` is given the parent is a marketable LIMIT order (caps
    slippage on thin names); otherwise it's a market order."""
    payload = {
        "symbol": symbol,
        "qty": str(qty),
        "side": side,
        "time_in_force": "gtc",
        "order_class": "oto",
        "stop_loss": {"stop_price": str(round(stop_price, 2))},
    }
    if limit_price is not None:
        payload["type"] = "limit"
        payload["limit_price"] = str(round(limit_price, 2))
    else:
        payload["type"] = "market"
    if client_order_id:
        payload["client_order_id"] = client_order_id
    return _post(f"{ORDER_URL}/orders", payload)


def extract_stop_leg_id(order):
    """Pull the child stop order id out of an OTO parent order response."""
    for leg in (order.get("legs") or []):
        if leg.get("type") in ("stop", "stop_limit"):
            return leg.get("id")
    return None


def cancel_order(order_id):
    if not order_id:
        return {"error": "no order_id"}
    try:
        r = _session().delete(f"{ORDER_URL}/orders/{order_id}", timeout=10)
        if r.status_code in (200, 204):
            return {"ok": True}
        return {"error": f"status {r.status_code}"}
    except Exception as e:
        return {"error": str(e)}


def replace_stop_order(order_id, new_stop_price=None, new_qty=None):
    """PATCH a resting broker stop. Used to move the stop (trailing) and/or shrink
    its qty after a partial exit so it always matches the remaining position.
    Returns the updated order or an error dict."""
    if not order_id:
        return {"error": "no order_id"}
    payload = {}
    if new_stop_price is not None:
        payload["stop_price"] = str(round(new_stop_price, 2))
    if new_qty is not None:
        payload["qty"] = str(int(new_qty))
    if not payload:
        return {"error": "nothing to update"}
    try:
        r = _session().patch(f"{ORDER_URL}/orders/{order_id}", json=payload, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"error": str(e)}


def get_position_status(symbol):
    """Return ('held'|'flat'|'unknown', position). 'flat' only on a definitive
    404 so a transient API error doesn't get mistaken for a closed position."""
    try:
        r = _session().get(f"{ORDER_URL}/positions/{symbol}", timeout=10)
        if r.status_code == 200:
            return "held", r.json()
        if r.status_code == 404:
            return "flat", None
        return "unknown", None
    except Exception:
        return "unknown", None


def flatten_position(symbol, side_to_close, stop_order_id=None):
    """Cancel the resting protective stop (if any), then close exactly what the
    broker shows we hold at market. `side_to_close` closes the position: 'sell'
    to exit a long, 'buy' to cover a short. Reading the real broker qty avoids
    overselling if the broker stop already partially/fully filled."""
    if stop_order_id:
        cancel_order(stop_order_id)
    status, pos = get_position_status(symbol)
    if status == "flat":
        return {"already_flat": True}
    if status == "unknown" or not pos:
        return {"error": "position status unknown, skip to avoid oversell"}
    actual_qty = abs(int(float(pos.get("qty", 0))))
    if actual_qty == 0:
        return {"already_flat": True}
    return place_market_order(symbol, actual_qty, side_to_close)


def load_state():
    if os.path.exists(ACTIVE_STATE_PATH):
        with open(ACTIVE_STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        state.setdefault("exited_symbols", {})
        state.setdefault("layer_state", {})
        return state
    return {"positions": {}, "trade_log": [], "signals": {}, "layer_state": {}, "market_state": {}, "exited_symbols": {}}


def save_state(state):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    # Atomic write: dump to a temp file in the same dir, then os.replace so a
    # crash mid-write can never leave a half-written / corrupt state file.
    tmp = ACTIVE_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ACTIVE_STATE_PATH)


def log_trade(state, action, symbol, details):
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "symbol": symbol,
        "details": details,
    }
    state["trade_log"].append(entry)
    log_line(f"TRADE {action} {symbol} qty={details.get('qty')} price={details.get('price') or details.get('exit_price')}")
    save_state(state)


def check_market_open():
    clock = get_clock()
    if clock.get("is_open"):
        return True, clock
    next_open = clock.get("next_open", "unknown")
    next_close = clock.get("next_close", "unknown")
    print(f"  Market closed. Next open: {next_open}  |  Next close: {next_close}")
    return False, clock


def parse_iso(ts):
    if not ts:
        return None
    try:
        ts_clean = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(ts_clean)
    except Exception:
        return None


def wait_for_market_open():
    consecutive_errors = 0
    while True:
        clock = get_clock()
        if clock.get("is_open"):
            print("  Market is now OPEN!")
            next_close = parse_iso(clock.get("next_close"))
            if next_close:
                taiwan_close = next_close.astimezone().strftime("%H:%M")
                print(f"  Scheduled close: {next_close.strftime('%Y-%m-%d %H:%M:%S')} ET")
            return clock

        next_open_str = clock.get("next_open")
        if not next_open_str:
            # No next_open means the /clock call did not succeed. _get() swallows
            # the real exception into clock["error"] — surface it instead of
            # silently looping forever (that hid the true cause for a whole day).
            consecutive_errors += 1
            reason = clock.get("error", "unknown (clock response had no next_open and no error field)")
            msg = f"Cannot determine next open time (attempt {consecutive_errors}): {reason}"
            print(f"  {msg}, retry in 60s...")
            log_line(f"wait_for_market_open: {msg}")
            if consecutive_errors in (3, 10) or consecutive_errors % 30 == 0:
                print("  ⚠️  Clock endpoint keeps failing — check APCA_API_KEY_ID / "
                      "APCA_API_SECRET_KEY, network, or Alpaca status. Still retrying.")
                log_line("wait_for_market_open: clock endpoint sustained failure — "
                         "check API keys / network / Alpaca status")
            time.sleep(60)
            continue
        consecutive_errors = 0

        next_open = parse_iso(next_open_str)
        if not next_open:
            time.sleep(60)
            continue

        now_utc = datetime.now(timezone.utc)
        wait_seconds = max(1, int((next_open - now_utc).total_seconds()))

        if wait_seconds > 36000:
            print(f"  Market closed. Next open: {next_open_str} ({wait_seconds // 3600}h from now)")
            print(f"  Sleeping 1 hour, will re-check...")
            time.sleep(min(3600, wait_seconds))
            continue

        hours = wait_seconds // 3600
        minutes = (wait_seconds % 3600) // 60
        seconds = wait_seconds % 60

        print(f"  Market closed. Next open: {next_open_str} ({hours}h {minutes}m {seconds}s from now)")
        print(f"  Taiwan time (UTC+8): {(next_open + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Waiting until market opens...")

        if wait_seconds < 600:
            time.sleep(wait_seconds)
        else:
            for remaining in range(wait_seconds, 0, -60):
                if remaining <= 60:
                    break
                mins_left = remaining // 60
                print(f"  ... {mins_left} minutes until market open")
                time.sleep(60)

            final_wait = max(1, wait_seconds % 60)
            if final_wait > 0:
                time.sleep(final_wait)


def print_daily_summary(state, start_equity, trading_date):
    print("\n")
    print("=" * 65)
    print(f"  DAILY TRADING SUMMARY - {trading_date}")
    print("=" * 65)

    account = get_account()
    end_equity = float(account.get("equity", start_equity))
    daily_pnl = end_equity - start_equity
    daily_pnl_pct = (daily_pnl / start_equity) * 100 if start_equity > 0 else 0

    pnl_sign = "+" if daily_pnl >= 0 else ""
    print(f"\n  Start Equity  : ${start_equity:,.2f}")
    print(f"  End Equity    : ${end_equity:,.2f}")
    print(f"  Daily P&L     : {pnl_sign}${daily_pnl:,.2f}  ({pnl_sign}{daily_pnl_pct:.2f}%)")

    today_trades = [
        t for t in state.get("trade_log", [])
        if t.get("timestamp", "").startswith(trading_date) or
           t.get("timestamp", "").startswith(str(int(trading_date[:4]) - 1))  # handle year boundary
    ]
    today_trades = [t for t in state.get("trade_log", [])][-20:]

    if today_trades:
        print(f"\n  Today's Trades ({len(today_trades)}):")
        for t in today_trades:
            ts = t.get("timestamp", "")[11:19]
            action = t.get("action", "?").ljust(12)
            sym = t.get("symbol", "?")
            details = t.get("details", {})
            extra = ""
            if "qty" in details:
                extra = f"x{details['qty']}"
            if "pnl_pct" in details:
                extra += f" P&L:{details['pnl_pct']:+.1f}%"
            print(f"    {ts}  {action} {sym:6s} {extra}")

    positions = get_all_positions()
    if positions:
        print(f"\n  Open Positions at Close ({len(positions)}):")
        for pos in positions:
            pnl = float(pos.get("unrealized_pl", 0) or 0)
            pnl_pct = float(pos.get("unrealized_plpc", 0) or 0) * 100
            pnl_sign = "+" if pnl >= 0 else ""
            print(f"    {pos['symbol']:6s}  {pos['qty']:>6s} sh  "
                  f"Entry ${float(pos['avg_entry_price']):.2f}  "
                  f"Now ${float(pos['current_price']):.2f}  "
                  f"P&L {pnl_sign}${pnl:,.2f} ({pnl_sign}{pnl_pct:.1f}%)")
    else:
        print(f"\n  Open Positions at Close: None")

    active_entries = state.get("layer_state", {})
    if active_entries:
        still_held = [s for s, i in active_entries.items() if i.get("status") == "entered"]
        if still_held:
            print(f"\n  Bot-Managed Positions Still Active: {', '.join(still_held)}")

    print(f"\n  Account Cash       : ${float(account.get('cash', 0)):,.2f}")
    print(f"  Buying Power       : ${float(account.get('buying_power', 0)):,.2f}")
    print("=" * 65)
    print(f"\n  Bot stopped. Market closed at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"  Run again tomorrow: python trade_bot.py run --live --auto-screen\n")


def reconcile_if_flat(symbol, state, dry_run=True):
    """If the broker shows no position but we still track one, the broker-side
    stop (or a manual/external close) must have filled. Clean up local state so
    it stops drifting. Returns True if it reconciled (caller should stop)."""
    if dry_run:
        return False
    layer_info = state["layer_state"].get(symbol, {})
    if not layer_info:
        return False
    status, _ = get_position_status(symbol)
    if status != "flat":
        return False
    print(f"  [{symbol}] Broker shows FLAT but state tracks a position -> broker stop likely filled; reconciling")
    stop_id = layer_info.get("stop_order_id")
    if stop_id:
        cancel_order(stop_id)  # cancel any dangling leg
    entry_price = layer_info.get("entry_price")
    del state["layer_state"][symbol]
    state["exited_symbols"][symbol] = datetime.now(timezone.utc).isoformat()
    log_trade(state, "STOP_FILLED", symbol, {
        "note": "broker stop filled or position closed externally",
        "entry_price": entry_price,
        "side": layer_info.get("side", "long"),
    })
    save_state(state)
    return True


def classify_signal(desc):
    """Bucket a signal description into an idea category so correlated signals
    (e.g. MACD- and RSI-divergence, both off the same price low) don't count as
    independent confirmation. Categories: trend / momentum / pattern / sentiment."""
    d = desc.lower()
    if "macd" in d or "rsi" in d:
        return "momentum"
    if any(k in d for k in ("w-bottom", "h&s", "vcp", "round bottom", "head", "neckline", "shoulders")):
        return "pattern"
    if "sentiment" in d:
        return "sentiment"
    if "ma" in d or "moving average" in d or "slope" in d or "cross" in d:
        return "trend"
    return "other"


def open_portfolio_risk(state):
    """Total dollars at risk if every open stop were hit (long or short)."""
    total = 0.0
    for info in state.get("layer_state", {}).values():
        entry = info.get("entry_price")
        stop = info.get("stop_loss")
        qty = info.get("current_qty", 0)
        if entry is None or stop is None:
            continue
        total += abs(entry - stop) * qty
    return total


def pre_entry_checks(symbol, entry_price, stop_price, shares, state, config, sector=None):
    """Centralised portfolio-level gates run before ANY entry (long or short).
    Returns (ok: bool, reason: str|None). Any failure blocks the entry."""
    account = get_account()
    equity = float(account.get("equity", 0)) or 1.0

    # (#6) Daily-loss circuit breaker: once the day is down past the limit,
    # stop opening anything new for the rest of the session.
    start_eq = state.get("session_start_equity")
    if start_eq:
        day_pl_pct = (equity - start_eq) / start_eq * 100
        limit = abs(config.get("daily_loss_limit_pct", 3.0))
        if day_pl_pct <= -limit:
            return False, f"daily loss limit hit ({day_pl_pct:.1f}% <= -{limit:.1f}%)"

    open_positions = state.get("layer_state", {})
    is_new = symbol not in open_positions

    # (#5) Max concurrent positions
    maxc = config.get("max_concurrent_positions", 5)
    if is_new and len(open_positions) >= maxc:
        return False, f"max concurrent positions reached ({len(open_positions)}/{maxc})"

    # (#5) Portfolio heat: total open risk + this trade's risk must stay under cap
    new_risk = abs(entry_price - stop_price) * shares
    heat = (open_portfolio_risk(state) + new_risk) / equity * 100
    max_heat = config.get("max_portfolio_heat_pct", 6.0)
    if heat > max_heat:
        return False, f"portfolio heat {heat:.1f}% > {max_heat:.1f}% cap"

    # (#8) Total exposure vs equity (guards against 4x paper margin over-leverage)
    new_notional = entry_price * shares
    open_notional = 0.0
    for p in get_all_positions():
        try:
            open_notional += abs(float(p.get("market_value", 0) or 0))
        except Exception:
            pass
    exposure = (open_notional + new_notional) / equity
    max_exp = config.get("max_total_exposure_pct", 0.6)
    if exposure > max_exp:
        return False, f"total exposure {exposure:.0%} > {max_exp:.0%} cap"

    # (#7) Sector concentration
    max_sector = config.get("max_positions_per_sector", 2)
    if sector and sector != "N/A":
        same = sum(1 for i in open_positions.values() if i.get("sector") == sector)
        if is_new and same >= max_sector:
            return False, f"sector '{sector}' already at {same}/{max_sector} positions"

    # (#11) Earnings blackout
    blackout = config.get("earnings_blackout_days", 3)
    if blackout and blackout > 0:
        dte = days_to_earnings(symbol)
        if dte is not None and dte <= blackout:
            return False, f"earnings in {dte}d (<= {blackout}d blackout)"

    return True, None


def reconcile_all_positions(state, dry_run=True):
    """Startup sweep: for every position we track locally, drop it if the broker
    shows flat (its stop must have filled while we were offline). Also warn about
    broker positions we are NOT tracking (orphans a human should look at)."""
    if dry_run:
        return
    tracked = list(state.get("layer_state", {}).keys())
    if tracked:
        print(f"\n  Reconciling {len(tracked)} tracked position(s) against broker...")
        for sym in tracked:
            reconcile_if_flat(sym, state, dry_run=False)

    broker_syms = {p.get("symbol") for p in get_all_positions()}
    orphans = broker_syms - set(state.get("layer_state", {}).keys())
    for sym in orphans:
        print(f"  [WARN] Broker holds {sym} but it is not in local state (untracked/orphan position)")


def take_partial_profit(symbol, layer_info, current_price, state, config, dry_run, side):
    """(#13) Scale out a fraction once the trade reaches N x initial risk (R),
    then move the stop to breakeven for the runner. Resizes the broker stop to
    the remaining qty so the server-side stop never exceeds what we still hold."""
    if not config.get("enable_partial_profit", True) or layer_info.get("partial_done"):
        return
    r = layer_info.get("initial_risk_per_share")
    entry = layer_info.get("entry_price")
    qty = layer_info.get("current_qty", 0)
    if not r or r <= 0 or not entry or qty < 2:
        return

    r_mult = (current_price - entry) / r if side == "long" else (entry - current_price) / r
    target = config.get("partial_profit_r_multiple", 1.5)
    if r_mult < target:
        return

    frac = config.get("partial_profit_fraction", 0.5)
    close_qty = max(1, int(qty * frac))
    if close_qty >= qty:
        return  # would flatten the whole thing; let the normal exit handle that

    close_side = "sell" if side == "long" else "buy"
    print(f"  [{symbol}] PARTIAL PROFIT: +{r_mult:.1f}R -> {close_side} {close_qty}/{qty}, stop -> breakeven")
    if dry_run:
        return

    o = place_market_order(symbol, close_qty, close_side)
    if "error" in o:
        print(f"  [{symbol}] PARTIAL ORDER FAILED: {o['error']}")
        return

    remaining = qty - close_qty
    layer_info["current_qty"] = remaining
    layer_info["partial_done"] = True
    to_breakeven = config.get("move_stop_to_breakeven_after_partial", True)
    new_stop = round(entry, 2) if to_breakeven else layer_info.get("stop_loss")
    if to_breakeven:
        layer_info["stop_loss"] = new_stop
    # Always resize the broker stop to the remaining qty; also move it if breakeven.
    if layer_info.get("stop_order_id"):
        res = replace_stop_order(layer_info["stop_order_id"], new_stop, remaining)
        if "error" in res:
            print(f"  [{symbol}] WARN: could not resize broker stop after partial: {res['error']}")
        elif res.get("id"):
            layer_info["stop_order_id"] = res["id"]
    state["layer_state"][symbol] = layer_info
    log_trade(state, "PARTIAL", symbol, {
        "qty": close_qty, "price": current_price, "r_multiple": round(r_mult, 2), "side": side,
    })
    save_state(state)


def process_exit_check(symbol, state, dry_run=True):
    """Check if an existing LONG position should be exited."""
    from bot_ta import get_bars, get_realtime_price, sma

    if reconcile_if_flat(symbol, state, dry_run):
        return

    layer_info = state["layer_state"].get(symbol, {})
    entry_price = layer_info.get("entry_price")
    current_stop = layer_info.get("stop_loss")

    if not entry_price:
        return

    bars = get_bars(symbol, limit=120)
    if not bars:
        return

    realtime_price = get_realtime_price(symbol)
    current_price = realtime_price if realtime_price else bars[-1]["c"]

    bar_close = bars[-1]["c"]
    price_gap_pct = abs(current_price - bar_close) / bar_close * 100 if bar_close > 0 else 0
    use_bar_signals = True

    if realtime_price and price_gap_pct > 3:
        print(f"  [{symbol}] Real-time ${realtime_price:.2f} differs {price_gap_pct:.1f}% from bar close ${bar_close:.2f}")
        closes = [b["c"] for b in bars]
        ma20 = sma(closes, 20)
        if ma20 and realtime_price > ma20 and bar_close < ma20:
            use_bar_signals = False
            print(f"  [{symbol}] Real-time above 20MA (${ma20:.2f}), skip bar-based exit, keep only stop checks")

    exit_result = should_exit_position(bars, entry_price, current_price, layer_info, use_bar_signals=use_bar_signals)

    if not exit_result["should_exit"]:
        # Scale out at target R first; this may shrink qty and move stop to breakeven.
        take_partial_profit(symbol, layer_info, current_price, state, load_config(), dry_run, "long")
        current_stop = layer_info.get("stop_loss")
        new_stop = update_trailing_stop(bars, entry_price, current_stop, layer_info, use_bar_signals=use_bar_signals)
        if new_stop and (current_stop is None or new_stop > current_stop):
            old_stop = current_stop
            layer_info["stop_loss"] = round(new_stop, 2)
            # Move the broker-side stop up to match the software trailing stop.
            if not dry_run and layer_info.get("stop_order_id"):
                res = replace_stop_order(layer_info["stop_order_id"], new_stop)
                if "error" in res:
                    print(f"  [{symbol}] WARN: could not move broker stop: {res['error']}")
                elif res.get("id"):
                    layer_info["stop_order_id"] = res["id"]
            state["layer_state"][symbol] = layer_info
            save_state(state)
            print(f"  [{symbol}] Trailing stop updated: ${old_stop:.2f} -> ${new_stop:.2f}")
        return

    reasons = exit_result["reasons"]
    for reason in reasons:
        print(f"  [{symbol}] EXIT SIGNAL: {reason}")

    # Hard stops (price breached the stop) act immediately. Soft, pattern-based
    # exits must clear two gates first, which is what kills the intraday churn:
    #   1) minimum holding period (don't dump a position minutes after entry)
    #   2) daily-close confirmation (only act near the close, so an intraday
    #      wick that recovers by close does NOT trigger a sell)
    if not exit_result.get("hard", False):
        cfg = load_config()
        entry_time_str = layer_info.get("entry_time")
        if entry_time_str:
            try:
                entry_time = datetime.fromisoformat(entry_time_str)
                min_hold = cfg.get("min_holding_hours", 24)
                if datetime.now(timezone.utc) - entry_time < timedelta(hours=min_hold):
                    print(f"  [{symbol}] Soft exit, but within min holding {min_hold}h -> HOLD")
                    return
            except Exception:
                pass
        if cfg.get("exit_requires_close_confirmation", True):
            confirm_min = cfg.get("exit_close_confirm_minutes", 25)
            clock = get_clock()
            next_close = parse_iso(clock.get("next_close"))
            near_close = False
            if next_close:
                mins_to_close = (next_close - datetime.now(timezone.utc)).total_seconds() / 60
                near_close = 0 <= mins_to_close <= confirm_min
            if not near_close:
                print(f"  [{symbol}] Soft exit signals -> waiting for daily-close confirmation "
                      f"(only acts within {confirm_min}m of close)")
                return
            print(f"  [{symbol}] Soft exit confirmed at daily close")

    if dry_run:
        print(f"  [{symbol}] [DRY RUN] Would EXIT position @ ${current_price:.2f}")
        state["layer_state"][symbol]["status"] = "exit_signal"
        state["layer_state"][symbol]["exit_price"] = current_price
        state["layer_state"][symbol]["exit_reasons"] = reasons
        save_state(state)
    else:
        print(f"  [{symbol}] [LIVE] Exiting position @ market (cancelling broker stop first)")
        order = flatten_position(symbol, "sell", layer_info.get("stop_order_id"))
        if order.get("already_flat"):
            print(f"  [{symbol}] Already flat at broker (stop filled) -> cleaning state")
            del state["layer_state"][symbol]
            state["exited_symbols"][symbol] = datetime.now(timezone.utc).isoformat()
            save_state(state)
        elif "error" in order:
            print(f"  [{symbol}] EXIT ORDER FAILED: {order['error']}")
            save_state(state)
        else:
            print(f"  [{symbol}] Exit order placed: {order.get('id')}")
            del state["layer_state"][symbol]
            state["exited_symbols"][symbol] = datetime.now(timezone.utc).isoformat()
            log_trade(state, "EXIT", symbol, {
                "order_id": order.get("id"),
                "exit_price": current_price,
                "entry_price": entry_price,
                "pnl_pct": round((current_price - entry_price) / entry_price * 100, 2),
                "reasons": reasons,
            })
            save_state(state)


def process_symbol(symbol, config, state, dry_run=True, short_only=False):
    print(f"\n  [{symbol}] Scanning...{' (short-only, market unfavorable for longs)' if short_only else ''}")
    sys.stdout.flush()

    ta = analyze_technicals(symbol)
    if ta.get("error"):
        print(f"  [{symbol}] ERROR: {ta['error']}")
        return

    sentiment = analyze_sentiment(symbol)

    bars = ta.get("bars") or []
    stock_trend = ta.get("trend", {})
    momentum = ta.get("momentum", {})
    can_long = ta.get("can_long", True)
    can_short = ta.get("can_short", False)
    sent_div, sent_desc = detect_sentiment_divergence(symbol, bars)

    trend_label = stock_trend.get("trend", "?").upper()
    trend_score = stock_trend.get("score", 0)
    mom_str = f"{momentum.get('pct', 0):+.1f}%" if momentum else "?"
    print(f"  [{symbol}] Price: ${ta['price']} | Trend: {trend_label}({trend_score}) | Mom{momentum.get('days',5)}d: {mom_str} | MA20: ${ta.get('ma20')} | RSI: {ta.get('rsi14')} | ATR: ${ta.get('atr14')}")
    print(f"  [{symbol}] Sentiment: {sentiment['sentiment_score']:.2f} ({sentiment['news_count']} news)")
    print(f"  [{symbol}] Signals: {len(ta['signals'])} technical")
    for sig in ta["signals"]:
        print(f"           -> {sig}")
    # (#10) Sentiment divergence is a weak, easily-noisy signal. By default it
    # is NOT counted as a full entry signal — it's shown as context and can only
    # tip a borderline case. Set sentiment_full_signal=true to count it fully.
    if sent_div:
        if config.get("sentiment_full_signal", False):
            print(f"  [{symbol}] Sentiment Divergence (counted): {sent_desc}")
            ta["signals"].append(sent_desc)
        else:
            print(f"  [{symbol}] Sentiment Divergence (context only): {sent_desc}")

    if ta.get("exit_signals"):
        for es in ta["exit_signals"]:
            print(f"  [{symbol}] !! EXIT SIGNAL: {es}")

    # When the market is unfavorable for longs, only evaluate short entries.
    if short_only:
        if can_short and ta.get("short_signals"):
            for ss in ta["short_signals"]:
                print(f"  [{symbol}] SHORT SIGNAL: {ss}")
            process_short_entry(symbol, ta, config, state, dry_run=dry_run)
        else:
            print(f"  [{symbol}] No short setup (can_short={can_short}, "
                  f"{len(ta.get('short_signals', []))} signals)")
        return

    all_signals_count = len(ta["signals"])

    # (#9) De-correlate signals. MACD-divergence and RSI-divergence both key off
    # the same price low, so two of them is really ~one independent read. Require
    # the signals to span >= signal_diversity_required distinct categories
    # (trend / momentum / pattern) so a setup isn't "confirmed" by echoes of one
    # idea.
    categories = {classify_signal(s) for s in ta["signals"]}
    setup_categories = categories - {"sentiment", "other"}
    diversity = len(setup_categories)
    min_diversity = config.get("signal_diversity_required", 2)

    # Serenity-style relative-strength gate (hybrid): leaders that beat the
    # market can enter on 2 signals; laggards must clear a higher bar. This
    # steers entries toward strong stocks instead of bottom-fishing weak ones.
    rs = ta.get("relative_strength")
    rs_min = config.get("relative_strength_min_pct", 0.0)
    if rs is not None and rs < rs_min:
        required_signals = config.get("rs_weak_signals_required", 3)
        rs_note = f"RS {rs:+.1f}% vs mkt (lagging -> need {required_signals} signals)"
    else:
        required_signals = 2
        rs_note = f"RS {rs:+.1f}% vs mkt" if rs is not None else "RS n/a"
    print(f"  [{symbol}] {rs_note}")
    enough_signals = all_signals_count >= required_signals
    enough_diversity = diversity >= min_diversity
    entry_ready = enough_signals and enough_diversity
    if enough_signals and not enough_diversity:
        print(f"  [{symbol}] Signals present but not diverse enough "
              f"({diversity}/{min_diversity} categories: {sorted(setup_categories)}) -> not ready")

    has_volume_spike = ta.get("volume_spike", False)
    if entry_ready and has_volume_spike:
        print(f"  [{symbol}] Volume confirmed: {ta.get('volume_ratio', 1.0):.1f}x avg")
    elif entry_ready and not has_volume_spike:
        print(f"  [{symbol}] CAUTION: Entry signals present but volume not elevated ({ta.get('volume_ratio', 1.0):.1f}x)")

    print(f"  [{symbol}] Entry ready: {entry_ready} (need >={required_signals} signals, have {all_signals_count})")

    if not entry_ready:
        if can_short and ta.get("short_signals"):
            for ss in ta["short_signals"]:
                print(f"  [{symbol}] SHORT SIGNAL: {ss}")
            process_short_entry(symbol, ta, config, state, dry_run=dry_run)
        return

    if not can_long:
        print(f"  [{symbol}] BLOCKED: Stock in {stock_trend.get('trend', 'downtrend').upper()}, won't buy falling knife")
        return

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cycle_key = f"daily_cycles_{today}"
    daily_cycles = state.setdefault(cycle_key, {})
    symbol_cycles = daily_cycles.get(symbol, 0)
    max_daily_cycles = config.get("max_daily_entry_cycles", 3)
    if symbol_cycles >= max_daily_cycles:
        print(f"  [{symbol}] BLOCKED: {symbol_cycles} entry cycles today (max {max_daily_cycles}), protection active")
        return

    from bot_ta import get_realtime_price
    realtime_price = get_realtime_price(symbol)
    analysis_price = ta["price"]
    if realtime_price and analysis_price:
        price_gap_pct = abs(realtime_price - analysis_price) / analysis_price * 100
        if price_gap_pct > 3:
            print(f"  [{symbol}] BLOCKED: Real-time ${realtime_price:.2f} differs {price_gap_pct:.1f}% from analysis ${analysis_price:.2f}, skip entry")
            return

    existing_pos = get_position(symbol)
    if existing_pos:
        print(f"  [{symbol}] Already holding {existing_pos['qty']} shares, skip entry")
        return

    if symbol in state["layer_state"]:
        layer_info = state["layer_state"][symbol]
        if layer_info.get("status") == "entered":
            print(f"  [{symbol}] Already entered, checking for next layer...")
            return

    if symbol in state.get("exited_symbols", {}):
        exit_time_str = state["exited_symbols"][symbol]
        try:
            exit_time = datetime.fromisoformat(exit_time_str)
            cooldown_hours = config.get("cooldown_hours", 24)
            if datetime.now(timezone.utc) - exit_time < timedelta(hours=cooldown_hours):
                remaining = cooldown_hours - (datetime.now(timezone.utc) - exit_time).total_seconds() / 3600
                print(f"  [{symbol}] Cooldown: exited {exit_time.strftime('%H:%M')}, re-entry blocked for {remaining:.0f}h")
                return
        except Exception:
            pass

    account = get_account()
    equity = float(account.get("equity", 100000))

    atr_values = ta.get("atr_values")
    stop_price, stop_method = calculate_stop_loss(bars, ta["price"], atr_values)
    total_shares = calculate_position_size(equity, ta["price"], stop_price)
    layers = calculate_layers(total_shares)

    # (#2) Default to entering full size in one order. The 3-layer split was
    # never actually pyramided (L2/L3 never fired), so it silently under-sized
    # every position to ~1/3. Set single_entry_full_size=false to keep the old
    # layer-1-only behaviour.
    single = config.get("single_entry_full_size", True)
    entry_qty = total_shares if single else layers["layer1"]
    absolute_stop, _ = calculate_absolute_stop(ta["price"])

    # (#5/#6/#7/#8/#11) Portfolio-level gates before committing capital.
    sector = get_sector(symbol)
    ok, reason = pre_entry_checks(symbol, ta["price"], stop_price, entry_qty, state, config, sector)
    if not ok:
        print(f"  [{symbol}] ENTRY BLOCKED (portfolio): {reason}")
        return

    print(f"  [{symbol}] === Trade Plan ===")
    print(f"  [{symbol}] Entry        : ${ta['price']:.2f}")
    print(f"  [{symbol}] Stop Loss    : ${stop_price:.2f} ({stop_method})")
    print(f"  [{symbol}] Absolute Stop: ${absolute_stop:.2f} (7-8% hard stop)")
    print(f"  [{symbol}] Position     : {entry_qty} shares ({'full size' if single else 'Layer 1 of ' + str(total_shares)})")
    risk_pct = (ta["price"] - stop_price) * entry_qty / equity * 100 if equity > 0 else 0
    print(f"  [{symbol}] Risk         : ${(ta['price'] - stop_price) * entry_qty:.2f} ({risk_pct:.1f}% of equity) | Sector: {sector or 'N/A'}")

    if dry_run:
        print(f"  [{symbol}] [DRY RUN] Would place OTO entry: BUY {entry_qty} {symbol} @ market, broker stop ${stop_price:.2f}")
        state["signals"][symbol] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "price": ta["price"],
            "stop_loss": stop_price,
            "absolute_stop": absolute_stop,
            "qty": entry_qty,
            "signals": ta["signals"],
        }
        daily_cycles[symbol] = symbol_cycles + 1
        state[cycle_key] = daily_cycles
        save_state(state)
    else:
        slip = config.get("entry_slippage_limit_pct", 0.5)
        limit_price = ta["price"] * (1 + slip / 100) if slip and slip > 0 else None
        lp_note = f"limit ${limit_price:.2f}" if limit_price else "market"
        print(f"  [{symbol}] [LIVE] Placing entry (OTO): BUY {entry_qty} {symbol} @ {lp_note}, stop ${stop_price:.2f} at broker")
        order = place_entry_with_stop(symbol, entry_qty, "buy", stop_price, limit_price=limit_price)
        if "error" in order:
            print(f"  [{symbol}] ORDER FAILED: {order['error']}")
        else:
            stop_order_id = extract_stop_leg_id(order)
            print(f"  [{symbol}] Order placed: {order.get('id')} | Status: {order.get('status')} | Broker stop leg: {stop_order_id}")
            state["layer_state"][symbol] = {
                "status": "entered",
                "side": "long",
                "entry_price": ta["price"],
                "entry_time": datetime.now(timezone.utc).isoformat(),
                "stop_loss": stop_price,
                "absolute_stop": absolute_stop,
                "sector": sector,
                "initial_risk_per_share": round(ta["price"] - stop_price, 4),
                "partial_done": False,
                "current_qty": entry_qty,
                "order_id": order.get("id"),
                "stop_order_id": stop_order_id,
            }
            daily_cycles[symbol] = symbol_cycles + 1
            state[cycle_key] = daily_cycles
            log_trade(state, "ENTRY", symbol, {
                "order_id": order.get("id"),
                "stop_order_id": stop_order_id,
                "qty": entry_qty,
                "price": ta["price"],
                "stop_loss": stop_price,
                "absolute_stop": absolute_stop,
                "signals": ta["signals"],
            })
        save_state(state)


def process_short_entry(symbol, ta, config, state, dry_run=True):
    """Open a short position when bearish signals + downtrend align.
    Mirrors the long entry path but inverted: the stop sits ABOVE entry and
    profit accrues as price falls. Gated by config `enable_short_selling`."""
    if not config.get("enable_short_selling", False):
        print(f"  [{symbol}] SHORT disabled (enable_short_selling=false)")
        return

    short_signals = ta.get("short_signals", [])
    required = config.get("short_entry_signals_required", 3)
    if len(short_signals) < required:
        print(f"  [{symbol}] SHORT: {len(short_signals)}/{required} signals, not enough")
        return

    # (#14) Only short laggards. Shorting a market-leading, strong-RS name (the
    # long watchlist is full of them) is fighting the trend. Require relative
    # strength at/below the ceiling so shorts target underperformers.
    rs = ta.get("relative_strength")
    rs_ceiling = config.get("short_max_relative_strength_pct", 0.0)
    if rs is not None and rs > rs_ceiling:
        print(f"  [{symbol}] SHORT BLOCKED: RS {rs:+.1f}% > {rs_ceiling:.1f}% (leader, not a laggard)")
        return

    bars = ta.get("bars") or []
    price = ta.get("price")
    if not price:
        return

    # --- entry guards (mirror the long path) ---
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cycle_key = f"daily_cycles_{today}"
    daily_cycles = state.setdefault(cycle_key, {})
    max_daily_cycles = config.get("max_daily_entry_cycles", 1)
    if daily_cycles.get(symbol, 0) >= max_daily_cycles:
        print(f"  [{symbol}] SHORT BLOCKED: {daily_cycles.get(symbol)} entry cycles today (max {max_daily_cycles})")
        return

    from bot_ta import get_realtime_price
    realtime_price = get_realtime_price(symbol)
    if realtime_price and price:
        gap = abs(realtime_price - price) / price * 100
        if gap > 3:
            print(f"  [{symbol}] SHORT BLOCKED: real-time ${realtime_price:.2f} differs {gap:.1f}% from analysis ${price:.2f}")
            return

    if get_position(symbol):
        print(f"  [{symbol}] SHORT BLOCKED: already holding a position")
        return
    if symbol in state.get("layer_state", {}):
        print(f"  [{symbol}] SHORT BLOCKED: already have an active entry")
        return
    if symbol in state.get("exited_symbols", {}):
        try:
            exit_time = datetime.fromisoformat(state["exited_symbols"][symbol])
            cd = config.get("cooldown_hours", 24)
            if datetime.now(timezone.utc) - exit_time < timedelta(hours=cd):
                remaining = cd - (datetime.now(timezone.utc) - exit_time).total_seconds() / 3600
                print(f"  [{symbol}] SHORT BLOCKED: cooldown, re-entry in {remaining:.0f}h")
                return
        except Exception:
            pass

    account = get_account()
    equity = float(account.get("equity", 100000))
    atr_values = ta.get("atr_values")
    stop_price, stop_method = calculate_stop_loss_short(bars, price, atr_values)
    total_shares = calculate_position_size(equity, price, stop_price, side="short")
    layers = calculate_layers(total_shares)
    single = config.get("single_entry_full_size", True)
    entry_qty = total_shares if single else layers["layer1"]
    absolute_stop, _ = calculate_absolute_stop_short(price)

    sector = get_sector(symbol)
    ok, reason = pre_entry_checks(symbol, price, stop_price, entry_qty, state, config, sector)
    if not ok:
        print(f"  [{symbol}] SHORT BLOCKED (portfolio): {reason}")
        return

    print(f"  [{symbol}] === SHORT Trade Plan ===")
    print(f"  [{symbol}] Entry (short): ${price:.2f}")
    print(f"  [{symbol}] Stop Loss    : ${stop_price:.2f} ({stop_method}) [above entry]")
    print(f"  [{symbol}] Absolute Stop: ${absolute_stop:.2f}")
    print(f"  [{symbol}] Position     : {entry_qty} shares ({'full size' if single else 'Layer 1 of ' + str(total_shares)})")
    risk_pct = (stop_price - price) * entry_qty / equity * 100 if equity > 0 else 0
    print(f"  [{symbol}] Risk         : ${(stop_price - price) * entry_qty:.2f} ({risk_pct:.1f}% of equity) | Sector: {sector or 'N/A'}")

    if dry_run:
        print(f"  [{symbol}] [DRY RUN] Would place SHORT (OTO): SELL {entry_qty} {symbol} @ market, broker stop ${stop_price:.2f}")
        return

    slip = config.get("entry_slippage_limit_pct", 0.5)
    limit_price = price * (1 - slip / 100) if slip and slip > 0 else None
    lp_note = f"limit ${limit_price:.2f}" if limit_price else "market"
    print(f"  [{symbol}] [LIVE] Placing SHORT (OTO): SELL {entry_qty} {symbol} @ {lp_note}, stop ${stop_price:.2f} at broker")
    order = place_entry_with_stop(symbol, entry_qty, "sell", stop_price, limit_price=limit_price)
    if "error" in order:
        print(f"  [{symbol}] SHORT ORDER FAILED: {order['error']}")
        save_state(state)
        return

    stop_order_id = extract_stop_leg_id(order)
    print(f"  [{symbol}] Short order placed: {order.get('id')} | Status: {order.get('status')} | Broker stop leg: {stop_order_id}")
    state["layer_state"][symbol] = {
        "status": "entered",
        "side": "short",
        "entry_price": price,
        "entry_time": datetime.now(timezone.utc).isoformat(),
        "stop_loss": stop_price,
        "absolute_stop": absolute_stop,
        "sector": sector,
        "initial_risk_per_share": round(stop_price - price, 4),
        "partial_done": False,
        "current_qty": entry_qty,
        "order_id": order.get("id"),
        "stop_order_id": stop_order_id,
    }
    daily_cycles[symbol] = daily_cycles.get(symbol, 0) + 1
    state[cycle_key] = daily_cycles
    log_trade(state, "SHORT_ENTRY", symbol, {
        "order_id": order.get("id"),
        "stop_order_id": stop_order_id,
        "qty": entry_qty,
        "price": price,
        "stop_loss": stop_price,
        "absolute_stop": absolute_stop,
        "signals": short_signals,
    })
    save_state(state)


def process_short_exit_check(symbol, state, dry_run=True):
    """Check whether an existing SHORT position should be covered (bought back)."""
    from bot_ta import get_bars, get_realtime_price

    if reconcile_if_flat(symbol, state, dry_run):
        return

    layer_info = state["layer_state"].get(symbol, {})
    entry_price = layer_info.get("entry_price")
    current_stop = layer_info.get("stop_loss")
    if not entry_price:
        return

    bars = get_bars(symbol, limit=120)
    if not bars:
        return

    realtime_price = get_realtime_price(symbol)
    current_price = realtime_price if realtime_price else bars[-1]["c"]

    exit_result = should_exit_short_position(bars, entry_price, current_price, layer_info)

    if not exit_result["should_exit"]:
        take_partial_profit(symbol, layer_info, current_price, state, load_config(), dry_run, "short")
        current_stop = layer_info.get("stop_loss")
        new_stop = update_trailing_stop_short(bars, entry_price, current_stop, layer_info)
        if new_stop and (current_stop is None or new_stop < current_stop):
            old_stop = current_stop
            layer_info["stop_loss"] = round(new_stop, 2)
            # Lower the broker-side buy-stop to match the software trailing stop.
            if not dry_run and layer_info.get("stop_order_id"):
                res = replace_stop_order(layer_info["stop_order_id"], new_stop)
                if "error" in res:
                    print(f"  [{symbol}] WARN: could not move broker stop: {res['error']}")
                elif res.get("id"):
                    layer_info["stop_order_id"] = res["id"]
            state["layer_state"][symbol] = layer_info
            save_state(state)
            print(f"  [{symbol}] SHORT trailing stop lowered: ${old_stop:.2f} -> ${new_stop:.2f}")
        return

    for reason in exit_result["reasons"]:
        print(f"  [{symbol}] SHORT EXIT SIGNAL: {reason}")

    # Soft covers must clear the same two gates as long soft exits.
    if not exit_result.get("hard", False):
        cfg = load_config()
        entry_time_str = layer_info.get("entry_time")
        if entry_time_str:
            try:
                entry_time = datetime.fromisoformat(entry_time_str)
                min_hold = cfg.get("min_holding_hours", 24)
                if datetime.now(timezone.utc) - entry_time < timedelta(hours=min_hold):
                    print(f"  [{symbol}] Soft cover, but within min holding {min_hold}h -> HOLD")
                    return
            except Exception:
                pass
        if cfg.get("exit_requires_close_confirmation", True):
            confirm_min = cfg.get("exit_close_confirm_minutes", 25)
            clock = get_clock()
            next_close = parse_iso(clock.get("next_close"))
            near_close = False
            if next_close:
                mins_to_close = (next_close - datetime.now(timezone.utc)).total_seconds() / 60
                near_close = 0 <= mins_to_close <= confirm_min
            if not near_close:
                print(f"  [{symbol}] Soft cover -> waiting for daily-close confirmation "
                      f"(only acts within {confirm_min}m of close)")
                return
            print(f"  [{symbol}] Soft cover confirmed at daily close")

    if dry_run:
        print(f"  [{symbol}] [DRY RUN] Would COVER short @ ${current_price:.2f}")
        return

    print(f"  [{symbol}] [LIVE] Covering short @ market (cancelling broker stop first)")
    order = flatten_position(symbol, "buy", layer_info.get("stop_order_id"))
    if order.get("already_flat"):
        print(f"  [{symbol}] Already flat at broker (stop filled) -> cleaning state")
        del state["layer_state"][symbol]
        state["exited_symbols"][symbol] = datetime.now(timezone.utc).isoformat()
        save_state(state)
    elif "error" in order:
        print(f"  [{symbol}] COVER ORDER FAILED: {order['error']}")
        save_state(state)
    else:
        print(f"  [{symbol}] Cover order placed: {order.get('id')}")
        del state["layer_state"][symbol]
        state["exited_symbols"][symbol] = datetime.now(timezone.utc).isoformat()
        log_trade(state, "COVER", symbol, {
            "order_id": order.get("id"),
            "exit_price": current_price,
            "entry_price": entry_price,
            "pnl_pct": round((entry_price - current_price) / entry_price * 100, 2),
        })
        save_state(state)


def cmd_run(args):
    config = load_config()
    dry_run = args.dry_run
    set_state_mode(dry_run)
    state = load_state()
    watchlist = config.get("watchlist", [])
    interval = config.get("scan_interval_seconds", 300)

    # Reconcile local state against the broker before trading, so a stop that
    # filled while we were offline doesn't leave a ghost position in state.
    reconcile_all_positions(state, dry_run)

    if args.auto_screen and not dry_run:
        print("\n  === Running Fundamental Screen Before Trading ===")
        try:
            results = screen_stocks(None, verbose=False)
            if results:
                max_syms = config.get("watchlist_max_size", 10)
                update_watchlist_from_screen(results, max_symbols=max_syms)
                config = load_config()
                watchlist = config.get("watchlist", [])
        except Exception as e:
            print(f"  Screen failed: {e}, using existing watchlist")

    print("=" * 60)
    print("  TRADING BOT - FULL AUTO MODE")
    print(f"  Watchlist ({len(watchlist)}): {', '.join(watchlist)}")
    print(f"  Scan interval: {interval}s")
    print(f"  Mode: {'DRY RUN' if dry_run else 'LIVE'}")
    print(f"  Market open: auto-wait  |  Market close: auto-stop + summary")
    print("=" * 60)

    clock = get_clock()
    if not clock.get("is_open") and not args.force:
        wait_for_market_open()
        clock = get_clock()

    account = get_account()
    start_equity = float(account.get("equity", 100000))
    trading_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state["session_start_equity"] = start_equity  # (#6) daily-loss circuit breaker baseline

    print(f"\n  Trading session started. Equity: ${start_equity:,.2f}")
    print(f"  Date: {trading_date}")
    save_state(state)

    try:
        scan_count = 0
        while True:
            scan_count += 1
            now = datetime.now(timezone.utc)
            heartbeat = f"Scan #{scan_count} @ {now.strftime('%Y-%m-%d %H:%M:%S')} UTC | open positions: {len(state.get('layer_state', {}))}"
            print(f"\n--- {heartbeat} ---")
            log_line(heartbeat)

            clock = get_clock()
            if not clock.get("is_open"):
                # Market is closed -> end the session and print the daily summary.
                # NOTE: when closed, Alpaca's `next_close` points to the NEXT
                # session's close (a FUTURE time), so the old
                # `minutes_to_close < -2` guard was never true and the bot ran
                # straight through the close, scanning 24/7 across days. A valid
                # closed clock carries `next_open`; if that's missing the clock
                # read likely failed, so retry rather than exit on a transient glitch.
                if clock.get("next_open"):
                    print("  Market closed. Generating daily summary...")
                    break
                print("  Clock read unclear (no is_open/next_open); retry in 30s...")
                log_line("cmd_run: clock read unclear while checking close; retrying")
                time.sleep(30)
                continue

            next_close = parse_iso(clock.get("next_close"))
            if next_close:
                seconds_to_close = (next_close - datetime.now(timezone.utc)).total_seconds()
                if 0 < seconds_to_close < 600:
                    mins = int(seconds_to_close // 60)
                    secs = int(seconds_to_close % 60)
                    print(f"  [!] Market closes in {mins}m {secs}s - this will be the last scan")

            market_trend = check_market_trend()
            state["market_state"] = market_trend
            save_state(state)

            if market_trend["is_bullish"]:
                print(f"  Market: BULLISH ({market_trend['details']})")
            elif market_trend["can_trade"]:
                print(f"  Market: CAUTIOUS ({market_trend['details']})")
            else:
                print(f"  Market: BEARISH - skipping entries ({market_trend['details']})")

            allow_short = config.get("enable_short_selling", False)
            for symbol in watchlist:
                try:
                    active = state.get("layer_state", {}).get(symbol)
                    if active and active.get("status") == "entered":
                        if active.get("side") == "short":
                            process_short_exit_check(symbol, state, dry_run=dry_run)
                        else:
                            process_exit_check(symbol, state, dry_run=dry_run)

                    market_ok = market_trend.get("can_trade") or args.force
                    if market_ok:
                        process_symbol(symbol, config, state, dry_run=dry_run)
                    elif allow_short:
                        # Longs are off the table in this market; still hunt shorts.
                        process_symbol(symbol, config, state, dry_run=dry_run, short_only=True)
                    else:
                        print(f"  [{symbol}] Skipped (market not favorable)")
                except Exception as e:
                    print(f"  [{symbol}] ERROR: {e}")
                    log_line(f"ERROR {symbol}: {e}")

            save_state(state)

            if next_close:
                seconds_to_close = (next_close - datetime.now(timezone.utc)).total_seconds()
                if seconds_to_close <= 0:
                    print("\n  Market just closed. Generating daily summary...")
                    break

            # (#16) Poll faster while holding: stops are software-assisted, so a
            # 15-min gap can mean big slippage on a fast drop. When flat, use the
            # slower scan cadence to save API calls.
            holding = len(state.get("layer_state", {})) > 0
            wait = config.get("fast_poll_seconds_when_holding", 120) if holding else interval
            print(f"\n  Next scan in {wait}s ({'holding -> fast poll' if holding else 'flat -> normal'})...")
            time.sleep(wait)

    except KeyboardInterrupt:
        print("\n\n  Bot stopped by user.")

    print_daily_summary(state, start_equity, trading_date)
    save_state(state)


def cmd_scan(args):
    config = load_config()
    set_state_mode(True)  # scan is always a simulation; never touch live state
    state = load_state()
    market_trend = check_market_trend()
    print(f"  Market: {'BULLISH' if market_trend['is_bullish'] else 'BEARISH'} ({market_trend['details']})")
    process_symbol(args.symbol.upper(), config, state, dry_run=True)


def cmd_watchlist(args):
    config = load_config()

    if args.action == "show":
        print("  Watchlist:")
        for i, sym in enumerate(config.get("watchlist", []), 1):
            print(f"    {i}. {sym}")

    elif args.action == "add":
        symbol = args.symbol.upper()
        if symbol not in config["watchlist"]:
            config["watchlist"].append(symbol)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
            print(f"  Added {symbol} to watchlist")
        else:
            print(f"  {symbol} is already in watchlist")

    elif args.action == "remove":
        symbol = args.symbol.upper()
        if symbol in config["watchlist"]:
            config["watchlist"].remove(symbol)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=4, ensure_ascii=False)
            print(f"  Removed {symbol} from watchlist")
        else:
            print(f"  {symbol} is not in watchlist")


def cmd_status(args):
    set_state_mode(False)  # always report the live state
    state = load_state()

    print("=" * 60)
    print("  BOT STATUS")
    print(f"  Last updated: {state.get('updated_at', 'never')}")
    print("=" * 60)

    market_state = state.get("market_state", {})
    if market_state:
        trend_label = "BULLISH" if market_state.get("is_bullish") else "BEARISH"
        print(f"\n  Market Trend: {trend_label}")
        print(f"    {market_state.get('details', 'N/A')}")

    account = get_account()
    if "error" not in account:
        print(f"\n  Account:")
        print(f"    Cash         : ${float(account.get('cash', 0)):,.2f}")
        print(f"    Equity       : ${float(account.get('equity', 0)):,.2f}")
        print(f"    Buying Power : ${float(account.get('buying_power', 0)):,.2f}")

    positions = get_all_positions()
    if positions:
        print(f"\n  Open Positions ({len(positions)}):")
        for pos in positions:
            pnl = float(pos.get("unrealized_pl", 0) or 0)
            pnl_pct = float(pos.get("unrealized_plpc", 0) or 0) * 100
            print(f"    {pos['symbol']:6s} | {pos['qty']:8s} sh | "
                  f"Entry ${float(pos['avg_entry_price']):.2f} | "
                  f"Now ${float(pos['current_price']):.2f} | "
                  f"P&L ${pnl:+.2f} ({pnl_pct:+.1f}%)")

    if state.get("signals"):
        print(f"\n  Recent Signals ({len(state['signals'])}):")
        for sym, sig in state["signals"].items():
            ts = sig.get("timestamp", "")[:19]
            price = sig.get("price", 0)
            signals = sig.get("signals", [])
            print(f"    {sym:6s} | {ts} | ${price:.2f} | {len(signals)} signals")

    if state.get("layer_state"):
        print(f"\n  Active Entries ({len(state['layer_state'])}):")
        for sym, info in state["layer_state"].items():
            status = info.get("status", "unknown")
            layer = info.get("current_layer", "?")
            entry = info.get("entry_price", 0)
            stop = info.get("stop_loss", 0)
            abs_stop = info.get("absolute_stop", 0)
            exit_p = info.get("exit_price")
            reasons = info.get("exit_reasons", [])
            extra = f" | Exit ${exit_p:.2f}" if exit_p else ""
            extra += f" | Reasons: {', '.join(reasons[:2])}" if reasons else ""
            print(f"    {sym:6s} | L{layer} | Status: {status} | "
                  f"Entry ${entry:.2f} | Stop ${stop:.2f} | AbsStop ${abs_stop:.2f}{extra}")

    if state.get("trade_log"):
        print(f"\n  Trade Log ({len(state['trade_log'])}):")
        for trade in state["trade_log"][-10:]:
            ts = trade.get("timestamp", "")[:19]
            print(f"    {ts} | {trade['action']:12s} | {trade['symbol']}")


def cmd_screen(args):
    min_score = args.min_score or load_config().get("fundamental_min_score", 6)
    symbols = args.symbols if args.symbols else None
    if symbols:
        symbols = [s.upper().strip() for s in symbols.split(",")]

    results = screen_stocks(symbols, min_score=min_score, verbose=True)

    if args.auto_update and results:
        max_syms = load_config().get("watchlist_max_size", 10)
        update_watchlist_from_screen(results, max_symbols=max_syms)
    elif results:
        print(f"\n  (Use --auto-update to automatically set watchlist from top {load_config().get('watchlist_max_size', 10)})")


def main():
    parser = argparse.ArgumentParser(description="Alpaca Paper Trading Bot - Full Expert Strategy")
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    run_parser = subparsers.add_parser("run", help="Start continuous monitoring")
    run_parser.add_argument("--dry-run", action="store_true", default=True, help="Simulate only, no real orders")
    run_parser.add_argument("--live", action="store_false", dest="dry_run", help="Place real orders (paper)")
    run_parser.add_argument("--force", action="store_true", help="Run even when market closed/bearish")
    run_parser.add_argument("--auto-screen", action="store_true", help="Auto-run fundamental screening before trading")

    scan_parser = subparsers.add_parser("scan", help="Scan a single stock")
    scan_parser.add_argument("symbol", help="Stock symbol")

    screen_parser = subparsers.add_parser("screen", help="Fundamental screening from 100+ US stocks")
    screen_parser.add_argument("--symbols", default=None, help="Comma-separated symbols to screen (default: 100 stock universe)")
    screen_parser.add_argument("--min-score", type=int, default=None, help="Minimum fundamental score (default: 6)")
    screen_parser.add_argument("--auto-update", action="store_true", help="Auto-update watchlist with top picks")

    watch_parser = subparsers.add_parser("watchlist", help="Manage watchlist")
    watch_parser.add_argument("action", choices=["show", "add", "remove"])
    watch_parser.add_argument("symbol", nargs="?", default=None, help="Stock symbol for add/remove")

    status_parser = subparsers.add_parser("status", help="Show bot status and positions")

    args = parser.parse_args()

    if args.command == "run":
        cmd_run(args)
    elif args.command == "scan":
        cmd_scan(args)
    elif args.command == "screen":
        cmd_screen(args)
    elif args.command == "watchlist":
        cmd_watchlist(args)
    elif args.command == "status":
        cmd_status(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()