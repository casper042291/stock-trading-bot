import os
import json

_config = None


def _ensure_config():
    global _config
    if _config is None:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")
        with open(config_path, "r", encoding="utf-8") as f:
            _config = json.load(f)
    return _config


def load_config():
    return _ensure_config()


# ============================================================
# 第三部分：停損策略
# ============================================================

def calculate_absolute_stop(entry_price):
    config = _ensure_config()
    stop_pct = config.get("absolute_stop_loss_pct", 0.07)
    return entry_price * (1 - stop_pct), "absolute_7pct"


def calculate_stop_loss_swing_low(bars, entry_price):
    if not bars or len(bars) < 20:
        return None
    config = _ensure_config()
    buffer_pct = config.get("swing_low_buffer_pct", 0.02)
    swing_low = min(b["l"] for b in bars[-20:])
    buffered_stop = swing_low * (1 - buffer_pct)
    return buffered_stop


def calculate_stop_loss_atr(entry_price, atr_multiplier=2.0, atr_values=None):
    if atr_values is not None:
        latest_atr = atr_values[-1]
    else:
        return None

    if latest_atr is None or latest_atr <= 0:
        return None
    return entry_price - (atr_multiplier * latest_atr)


def calculate_stop_loss_ma(bars, entry_price, ma_period=20):
    from bot_ta import sma
    closes = [b["c"] for b in bars]
    ma_value = sma(closes, ma_period)
    if ma_value is None:
        return None
    return min(entry_price * 0.98, ma_value * 0.98)


def check_ma_consecutive_stop(bars, ma_period=20):
    config = _ensure_config()
    consecutive_days = config.get("ma_stop_consecutive_days", 3)

    closes = [b["c"] for b in bars]
    n = len(closes)
    if n < ma_period + consecutive_days:
        return False, None

    from bot_ta import sma_series
    ma_series = sma_series(closes, ma_period)

    count = 0
    for i in range(n - 1, n - consecutive_days - 1, -1):
        if i < 0 or ma_series[i] is None:
            break
        if closes[i] < ma_series[i]:
            count += 1
        else:
            break

    if count >= consecutive_days:
        return True, f"Closed below {ma_period}MA for {count} consecutive days"

    return False, None


def calculate_stop_loss(bars, entry_price, atr_values=None):
    config = _ensure_config()
    atr_mult = config.get("atr_stop_multiplier", 2.0)
    buffer_pct = config.get("swing_low_buffer_pct", 0.02)
    absolute_stop, absolute_method = calculate_absolute_stop(entry_price)

    swing_low = None
    if bars and len(bars) >= 20:
        raw_swing_low = min(b["l"] for b in bars[-20:])
        swing_low = raw_swing_low * (1 - buffer_pct)

    atr_stop = calculate_stop_loss_atr(entry_price, atr_mult, atr_values)
    ma_stop = calculate_stop_loss_ma(bars, entry_price)

    candidates = []
    candidates.append(("Absolute 7-8% rule", absolute_stop))

    if swing_low is not None and swing_low < entry_price:
        candidates.append((f"Swing Low buffer {buffer_pct:.0%}", swing_low))
    if atr_stop is not None and atr_stop < entry_price:
        candidates.append(("ATR-based (2x ATR)", atr_stop))
    if ma_stop is not None and ma_stop < entry_price:
        candidates.append(("MA-based (20MA)", ma_stop))

    candidates.sort(key=lambda x: x[1], reverse=True)

    best_stop = absolute_stop
    best_method = absolute_method

    for method, price in candidates:
        if price < entry_price:
            best_stop = price
            best_method = method
            break

    if best_stop >= entry_price:
        best_stop = entry_price * 0.93

    # Enforce a minimum stop distance so stops never sit inside the intraday
    # noise band (which caused tiny stops -> oversized positions -> whipsaw).
    min_stop_pct = config.get("min_stop_pct", 0.05)
    min_stop_atr_mult = config.get("min_stop_atr_multiple", 1.5)
    dist_floor = entry_price * (1 - min_stop_pct)
    if atr_values and atr_values[-1]:
        dist_floor = min(dist_floor, entry_price - min_stop_atr_mult * atr_values[-1])
    # never place the initial stop wider than the hard absolute stop
    dist_floor = max(dist_floor, absolute_stop)
    if best_stop > dist_floor:
        best_stop = dist_floor
        best_method += f" (widened >={min_stop_pct:.0%}/{min_stop_atr_mult}xATR)"

    return best_stop, best_method


# ============================================================
# 放空（Short）：停損 / 出場 / 移動停損（方向與做多相反）
#   做多：停損在進場價「下方」，跌破就停損；價漲才獲利。
#   放空：停損在進場價「上方」，漲破就停損；價跌才獲利。
# ============================================================

def calculate_absolute_stop_short(entry_price):
    config = _ensure_config()
    stop_pct = config.get("absolute_stop_loss_pct", 0.07)
    return entry_price * (1 + stop_pct), "absolute_7pct_short"


def calculate_stop_loss_short(bars, entry_price, atr_values=None):
    """放空停損：取「進場價上方」最貼近（最小）的保護價位，
    再用最小停損距離把太緊的停損往上撐開，且絕不超過絕對停損上限。"""
    config = _ensure_config()
    atr_mult = config.get("atr_stop_multiplier", 2.0)
    buffer_pct = config.get("swing_low_buffer_pct", 0.02)
    absolute_stop, absolute_method = calculate_absolute_stop_short(entry_price)

    candidates = [("Absolute 7-8% rule", absolute_stop)]

    # 近期擺動高點（swing high）上方加緩衝
    if bars and len(bars) >= 20:
        swing_high = max(b["h"] for b in bars[-20:])
        buffered = swing_high * (1 + buffer_pct)
        candidates.append((f"Swing High buffer {buffer_pct:.0%}", buffered))

    # ATR 停損
    if atr_values and atr_values[-1]:
        candidates.append(("ATR-based (2x ATR)", entry_price + atr_mult * atr_values[-1]))

    # 20MA 上方
    from bot_ta import sma
    closes = [b["c"] for b in bars] if bars else []
    ma = sma(closes, 20) if closes else None
    if ma is not None:
        candidates.append(("MA-based (20MA)", max(entry_price * 1.02, ma * 1.02)))

    # 只保留在進場價上方的候選，取最貼近者（最小）
    above = [(m, p) for (m, p) in candidates if p > entry_price]
    above.sort(key=lambda x: x[1])
    best_method, best_stop = above[0]

    # 最小停損距離：停損不可比 min_stop_pct / min_stop_atr 更靠近進場價，
    # 但也不可比絕對停損更遠（絕對停損是硬上限）。
    min_stop_pct = config.get("min_stop_pct", 0.05)
    min_stop_atr_mult = config.get("min_stop_atr_multiple", 1.5)
    dist_ceiling = entry_price * (1 + min_stop_pct)
    if atr_values and atr_values[-1]:
        dist_ceiling = max(dist_ceiling, entry_price + min_stop_atr_mult * atr_values[-1])
    dist_ceiling = min(dist_ceiling, absolute_stop)
    if best_stop < dist_ceiling:
        best_stop = dist_ceiling
        best_method += f" (widened >={min_stop_pct:.0%}/{min_stop_atr_mult}xATR)"

    return best_stop, best_method


def should_exit_short_position(bars, entry_price, current_price, symbol_state=None, use_bar_signals=True):
    """放空的出場（回補）判斷。與做多相同分成 HARD / SOFT：
    - hard：價格漲破停損 → 立即回補。
    - soft：多頭訊號出現（價站回均線、多頭背離）代表放空論點失效，
            需湊滿 soft_exit_signals_required 個，且由呼叫端等收盤確認。
    """
    config = _ensure_config()
    soft_required = config.get("soft_exit_signals_required", 2)

    hard_reasons = []
    soft_reasons = []

    absolute_stop, _ = calculate_absolute_stop_short(entry_price)
    if current_price >= absolute_stop:
        hard_reasons.append(f"Absolute stop (short): ${current_price:.2f} >= ${absolute_stop:.2f} (7-8% loss)")

    stop_price = symbol_state.get("stop_loss") if symbol_state else None
    if stop_price and current_price >= stop_price:
        hard_reasons.append(f"Stop hit (short): ${current_price:.2f} >= ${stop_price:.2f}")

    if use_bar_signals:
        from bot_ta import (
            detect_ma_signal, calculate_macd, calculate_rsi,
            detect_macd_divergence, detect_rsi_divergence,
        )
        # 對放空而言，「多頭訊號」就是回補的理由。
        ma_up, ma_desc = detect_ma_signal(bars, 20)
        if ma_up:
            soft_reasons.append(f"Cover: {ma_desc}")

        closes = [b["c"] for b in bars]
        macd_data = calculate_macd(closes)
        rsi_values = calculate_rsi(closes)
        mdiv, mdesc = detect_macd_divergence(bars, macd_data)
        if mdiv:
            soft_reasons.append(f"Cover: {mdesc}")
        rdiv, rdesc = detect_rsi_divergence(bars, rsi_values)
        if rdiv:
            soft_reasons.append(f"Cover: {rdesc}")

    has_hard = len(hard_reasons) > 0
    soft_exit = len(soft_reasons) >= soft_required
    reasons = hard_reasons + soft_reasons

    return {
        "should_exit": has_hard or soft_exit,
        "hard": has_hard,
        "reasons": reasons,
        "soft_count": len(soft_reasons),
        "severity": "critical" if has_hard else ("warning" if soft_exit else "info"),
    }


def update_trailing_stop_short(bars, entry_price, current_stop, symbol_state=None, use_bar_signals=True):
    """放空移動停損：價格跌到獲利門檻後，才把停損（buy-stop）往下移到
    20MA 上方；獲利後停損絕不高於進場價（最差打平）。"""
    if not use_bar_signals:
        return current_stop

    config = _ensure_config()
    ma_mid_period = config.get("trailing_stop_ma_mid", 20)
    activation_pct = config.get("trail_activation_pct", 0.06)

    from bot_ta import sma_series
    closes = [b["c"] for b in bars]
    current_price = closes[-1]

    # 尚未進入足夠獲利（價格未跌到 entry 下方 activation_pct）就不移動
    if entry_price and current_price > entry_price * (1 - activation_pct):
        return current_stop

    ma20_series = sma_series(closes, ma_mid_period)
    if not ma20_series or ma20_series[-1] is None:
        return current_stop

    new_stop = ma20_series[-1] * 1.02
    if entry_price:
        new_stop = min(new_stop, entry_price)  # 不高於進場價

    if current_stop is None or new_stop < current_stop:
        return new_stop
    return current_stop


# ============================================================
# 資金控管
# ============================================================

def calculate_position_size(equity, entry_price, stop_price, max_risk_pct=None, side="long"):
    if max_risk_pct is None:
        config = _ensure_config()
        max_risk_pct = config.get("max_risk_per_trade_pct", 2.0)

    # For a long the stop is below entry; for a short it is above. Risk per
    # share is the (positive) distance between entry and stop either way.
    risk_per_share = (entry_price - stop_price) if side == "long" else (stop_price - entry_price)
    if risk_per_share <= 0:
        return 0

    max_loss = equity * (max_risk_pct / 100.0)
    shares = int(max_loss / risk_per_share)

    config = _ensure_config()
    max_position_pct = config.get("max_position_pct", 0.2)
    max_shares_by_capital = int(equity * max_position_pct / entry_price)
    shares = min(shares, max_shares_by_capital)

    return max(shares, 1)


def calculate_layers(total_shares, layers_config=None):
    if layers_config is None:
        layers_config = _ensure_config().get("position_layers", [0.3, 0.3, 0.4])

    layer1 = max(1, int(total_shares * layers_config[0]))
    layer2 = max(1, int(total_shares * layers_config[1]))
    layer3 = max(0, total_shares - layer1 - layer2)

    return {"layer1": layer1, "layer2": layer2, "layer3": layer3, "total": layer1 + layer2 + layer3}


# ============================================================
# 第四部分：出場判斷（停利 / 停損）
# ============================================================

def should_exit_position(bars, entry_price, current_price, symbol_state=None, use_bar_signals=True):
    """Split exits into HARD (price-based) and SOFT (pattern-based).

    - hard_reasons: price has actually breached a stop -> act immediately,
      even intraday. These are unambiguous.
    - soft_reasons: chart-pattern warnings (distribution, trendline/MA break).
      Any single one of these was previously enough to dump the position on an
      intraday wick. Now we require `soft_exit_signals_required` of them, and
      the caller only acts on soft-only exits after daily-close confirmation.
    """
    config = _ensure_config()
    soft_required = config.get("soft_exit_signals_required", 2)

    hard_reasons = []
    soft_reasons = []

    absolute_stop, _ = calculate_absolute_stop(entry_price)
    if current_price <= absolute_stop:
        hard_reasons.append(f"Absolute stop triggered: ${current_price:.2f} <= ${absolute_stop:.2f} (7-8% loss)")

    stop_price = symbol_state.get("stop_loss") if symbol_state else None
    if stop_price and current_price <= stop_price:
        hard_reasons.append(f"Stop loss hit: ${current_price:.2f} <= ${stop_price:.2f}")

    if use_bar_signals:
        from bot_ta import check_distribution_signal, check_trendline_break, check_trailing_stop_trigger

        dist_triggered, dist_desc = check_distribution_signal(bars)
        if dist_triggered:
            soft_reasons.append(dist_desc)

        tl_break, tl_desc = check_trendline_break(bars)
        if tl_break:
            soft_reasons.append(tl_desc)

        trailing, trail_desc = check_trailing_stop_trigger(bars, entry_price)
        if trailing:
            soft_reasons.append(trail_desc)

        # Multi-day close below MA20 is itself a confirmed break -> count double
        # so it can carry a soft exit on its own.
        ma_stop, ma_desc = check_ma_consecutive_stop(bars, 20)
        if ma_stop:
            soft_reasons.append(ma_desc)
            soft_reasons.append(ma_desc + " (confirmed)")

    has_hard = len(hard_reasons) > 0
    soft_exit = len(soft_reasons) >= soft_required
    reasons = hard_reasons + soft_reasons

    return {
        "should_exit": has_hard or soft_exit,
        "hard": has_hard,
        "reasons": reasons,
        "soft_count": len(soft_reasons),
        "severity": "critical" if has_hard else ("warning" if soft_exit else "info"),
    }


def update_trailing_stop(bars, entry_price, current_stop, symbol_state=None, use_bar_signals=True):
    if not use_bar_signals:
        return current_stop

    config = _ensure_config()
    ma_mid_period = config.get("trailing_stop_ma_mid", 20)
    activation_pct = config.get("trail_activation_pct", 0.06)

    from bot_ta import sma_series
    closes = [b["c"] for b in bars]
    current_price = closes[-1]

    # Do NOT trail until the position is meaningfully in profit. Trailing to
    # MA20 right after entry jams the stop just under the entry price and gets
    # shaken out by normal noise -> the churn the user reported.
    if entry_price and current_price < entry_price * (1 + activation_pct):
        return current_stop

    ma20_series = sma_series(closes, ma_mid_period)
    if not ma20_series or ma20_series[-1] is None:
        return current_stop

    new_stop = ma20_series[-1] * 0.98

    # Once trailing activates, never let the stop sit below break-even: the
    # trade is already in profit, so at worst we should scratch it.
    if entry_price:
        new_stop = max(new_stop, entry_price)

    if current_stop is None or new_stop > current_stop:
        return new_stop

    return current_stop


def generate_trade_plan(symbol, bars, ta_result, account_equity):
    if not bars or ta_result.get("error"):
        return {"error": ta_result.get("error", "No data")}

    entry_price = ta_result.get("price")
    if not entry_price:
        return {"error": "No price data"}

    atr_values = ta_result.get("atr_values")
    stop_price, stop_method = calculate_stop_loss(bars, entry_price, atr_values)

    total_shares = calculate_position_size(account_equity, entry_price, stop_price)
    layers = calculate_layers(total_shares)

    risk_per_share = entry_price - stop_price
    total_risk = risk_per_share * total_shares
    risk_pct = (total_risk / account_equity) * 100 if account_equity > 0 else 0

    absolute_stop, _ = calculate_absolute_stop(entry_price)

    return {
        "symbol": symbol,
        "entry_price": round(entry_price, 2),
        "stop_loss": round(stop_price, 2),
        "stop_method": stop_method,
        "absolute_stop": round(absolute_stop, 2),
        "risk_per_share": round(risk_per_share, 2),
        "total_risk": round(total_risk, 2),
        "risk_pct": round(risk_pct, 2),
        "position_size": total_shares,
        "layers": layers,
    }


if __name__ == "__main__":
    from bot_ta import get_bars, analyze_technicals

    bars = get_bars("NVDA", limit=120)
    ta = analyze_technicals("NVDA")
    plan = generate_trade_plan("NVDA", bars, ta, 100000.0)
    print(json.dumps(plan, indent=2, default=str))
    print()
    exit_check = should_exit_position(bars, 100.0, ta.get("price", 0))
    print(json.dumps(exit_check, indent=2, default=str))