import requests
import os
import json

DATA_URL = "https://data.alpaca.markets/v2"
API_KEY = os.environ["APCA_API_KEY_ID"]
API_SECRET = os.environ["APCA_API_SECRET_KEY"]
HEADERS = {"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET}

_session = None
_config = None


def _get_session():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
    return _session


def _ensure_config():
    global _config
    if _config is None:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")
        with open(config_path, "r", encoding="utf-8") as f:
            _config = json.load(f)
    return _config


def get_bars(symbol, limit=100, timeframe="1D", feed="sip"):
    # feed defaults to SIP (full-market consolidated) so OHLC and especially
    # VOLUME are accurate — IEX is only ~2-3% of tape, which distorts the
    # volume-spike / distribution signals. adjustment="all" (split+dividend)
    # keeps MAs/trendlines continuous across splits; the most recent bar stays
    # anchored to the actual price, so current-price/stop checks are unaffected.
    # Falls back to IEX if SIP is unavailable on this account so we never return
    # an empty list and silently blind the bot.
    from datetime import datetime, timezone, timedelta
    url = f"{DATA_URL}/stocks/{symbol}/bars"
    start_date = (datetime.now(timezone.utc) - timedelta(days=200)).strftime("%Y-%m-%d")

    def _fetch(feed_name):
        params = {
            "timeframe": timeframe,
            "limit": limit,
            "start": start_date,
            "adjustment": "all",
            "feed": feed_name,
            # sort=desc so `limit` keeps the MOST RECENT `limit` bars, not the
            # oldest. With sort=asc + limit + no pagination the response was
            # truncated at the oldest 100 bars, leaving bars[-1] ~2 months stale
            # and every indicator computed on out-of-date data.
            "sort": "desc",
        }
        r = _get_session().get(url, params=params, timeout=15)
        r.raise_for_status()
        return r.json().get("bars") or []

    try:
        bars = _fetch(feed)
        if not bars and feed != "iex":
            bars = _fetch("iex")
    except Exception:
        try:
            bars = _fetch("iex")
        except Exception:
            return []
    if not bars:
        return []
    # API returned newest->oldest; indicators expect oldest->newest ascending.
    bars.reverse()
    return bars


def get_realtime_price(symbol):
    try:
        r = _get_session().get(
            f"{DATA_URL}/stocks/{symbol}/trades/latest?feed=iex",
            timeout=5
        )
        r.raise_for_status()
        trade = r.json().get("trade", {})
        price = trade.get("p")
        return float(price) if price else None
    except Exception:
        return None


def sma(values, period):
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def sma_series(values, period):
    n = len(values)
    if n < period:
        return [None] * n
    result = [None] * n
    window_sum = sum(values[:period])
    result[period - 1] = window_sum / period
    for i in range(period, n):
        window_sum += values[i] - values[i - period]
        result[i] = window_sum / period
    return result


def ema_series(values, period):
    n = len(values)
    if n < period:
        return [None] * n
    multiplier = 2.0 / (period + 1)
    result = [None] * n
    result[period - 1] = sum(values[:period]) / period
    for i in range(period, n):
        result[i] = (values[i] - result[i - 1]) * multiplier + result[i - 1]
    return result


def calculate_macd(closes, fast=12, slow=26, signal=9):
    n = len(closes)
    if n < slow + signal:
        return {"macd_line": [None] * n, "signal_line": [None] * n, "histogram": [None] * n}

    ema_fast = ema_series(closes, fast)
    ema_slow = ema_series(closes, slow)

    macd_line = [None] * n
    valid_macd = []
    for i in range(n):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            macd_line[i] = ema_fast[i] - ema_slow[i]
            valid_macd.append(macd_line[i])

    signal_line = [None] * n
    if len(valid_macd) >= signal:
        sig_ema = ema_series(valid_macd, signal)
        offset = n - len(valid_macd)
        for i, v in enumerate(sig_ema):
            if v is not None:
                signal_line[offset + i] = v

    histogram = [None] * n
    for i in range(n):
        if macd_line[i] is not None and signal_line[i] is not None:
            histogram[i] = macd_line[i] - signal_line[i]

    return {"macd_line": macd_line, "signal_line": signal_line, "histogram": histogram}


def calculate_rsi(closes, period=14):
    n = len(closes)
    if n < period + 1:
        return [None] * n

    gains = []
    losses = []
    for i in range(1, n):
        change = closes[i] - closes[i - 1]
        gains.append(change if change > 0 else 0)
        losses.append(abs(change) if change < 0 else 0)

    rsi = [None] * n
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def _rsi_val(ag, al):
        if al == 0:
            return 100.0
        return 100.0 - (100.0 / (1.0 + ag / al))

    rsi[period] = _rsi_val(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi[i + 1] = _rsi_val(avg_gain, avg_loss)

    return rsi


def calculate_atr(bars, period=14):
    n = len(bars)
    if n < period + 1:
        return [None] * n

    tr_values = [None] * n
    for i in range(1, n):
        high = bars[i]["h"]
        low = bars[i]["l"]
        prev_close = bars[i - 1]["c"]
        tr_values[i] = max(high - low, abs(high - prev_close), abs(low - prev_close))

    atr = [None] * n
    atr[period] = sum(v for v in tr_values[1:period + 1]) / period
    for i in range(period + 1, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr_values[i]) / period

    return atr


def volume_sma_series(volumes, period=50):
    return sma_series(volumes, period)


# ============================================================
# 趨勢過濾（防接飛刀）
# ============================================================

def check_stock_trend(bars):
    config = _ensure_config()
    ma_short = config.get("stock_trend_ma_short", 50)
    ma_long = config.get("stock_trend_ma_long", 200)

    closes = [b["c"] for b in bars]
    n = len(closes)

    if n < ma_short + 5:
        return {"trend": "unknown", "score": 0, "can_long": False, "can_short": False}

    ma20 = sma(closes, 20)
    ma50 = sma(closes, ma_short)
    ma200 = sma(closes, ma_long) if n >= ma_long else None

    if ma50 is None:
        return {"trend": "unknown", "score": 0, "can_long": False, "can_short": False}

    latest_close = closes[-1]

    above_ma20 = latest_close > ma20 if ma20 else False
    above_ma50 = latest_close > ma50
    above_ma200 = latest_close > ma200 if ma200 else None

    score = 0
    if above_ma20:
        score += 1
    if above_ma50:
        score += 2
    if above_ma200:
        score += 1

    if score >= 3:
        trend = "uptrend"
        can_long = True
        can_short = False
    elif score >= 1:
        trend = "neutral"
        can_long = True
        can_short = False
    else:
        trend = "downtrend"
        can_long = False
        can_short = True

    return {
        "trend": trend,
        "score": score,
        "can_long": can_long,
        "can_short": can_short,
        "close": round(latest_close, 2),
        "ma20": round(ma20, 2) if ma20 else None,
        "ma50": round(ma50, 2),
        "ma200": round(ma200, 2) if ma200 else None,
    }


def check_momentum(bars):
    config = _ensure_config()
    momentum_days = config.get("stock_momentum_days", 5)
    min_pct = config.get("stock_momentum_min_pct", 0.0)

    closes = [b["c"] for b in bars]
    n = len(closes)
    if n < momentum_days + 1:
        return {"positive": False, "pct": 0}

    past_close = closes[-(momentum_days + 1)]
    current_close = closes[-1]
    change_pct = (current_close - past_close) / past_close * 100

    return {
        "positive": change_pct >= min_pct,
        "pct": round(change_pct, 2),
        "days": momentum_days,
    }


def detect_bearish_reversal(bars):
    config = _ensure_config()

    closes = [b["c"] for b in bars]
    n = len(closes)
    if n < 50:
        return False, None

    rsi_values = calculate_rsi(closes)
    macd_data = calculate_macd(closes)

    rsi_now = rsi_values[-1]
    if rsi_now is not None and rsi_now > 70:
        for i in range(n - 2, max(n - 10, 0), -1):
            if rsi_values[i] is not None and rsi_values[i] < rsi_now - 10:
                return True, f"RSI overbought turning down: {rsi_now:.1f}"

    macd_line = macd_data["macd_line"]
    signal_line = macd_data["signal_line"]
    if macd_line[-1] is not None and signal_line[-1] is not None:
        if macd_line[-2] is not None and macd_line[-2] > signal_line[-2] and macd_line[-1] < signal_line[-1]:
            return True, "MACD bearish crossover"

    highs = [b["h"] for b in bars]
    recent_highs = highs[-30:]
    price_peaks = _find_local_extrema(recent_highs, 3, False)
    if len(price_peaks) >= 2:
        rsi_recent = rsi_values[-30:]
        sorted_peaks = sorted(price_peaks, key=lambda i: recent_highs[i], reverse=True)
        for a in range(len(sorted_peaks)):
            for b in range(a + 1, len(sorted_peaks)):
                ia, ib = sorted_peaks[a], sorted_peaks[b]
                if abs(ib - ia) < 5:
                    continue
                later_idx, earlier_idx = max(ia, ib), min(ia, ib)
                if recent_highs[later_idx] > recent_highs[earlier_idx]:
                    later_rsi = rsi_recent[later_idx] if rsi_recent[later_idx] is not None else float("inf")
                    earlier_rsi = rsi_recent[earlier_idx] if rsi_recent[earlier_idx] is not None else float("inf")
                    if later_rsi < earlier_rsi:
                        return True, "RSI bearish divergence: price higher high, RSI lower high"

    return False, None
# 第二部分：市場趨勢（Market Trend / 大盤環境確認）
# ============================================================

def check_market_trend():
    config = _ensure_config()
    index_sym = config.get("market_index", "SPY")
    ma_short = config.get("market_ma_short", 20)
    ma_long = config.get("market_ma_long", 60)

    bars = get_bars(index_sym, limit=120)
    if not bars or len(bars) < ma_long + 5:
        return {"is_bullish": False, "details": "Insufficient market data", "can_trade": False}

    closes = [b["c"] for b in bars]

    ma_short_series = sma_series(closes, ma_short)
    ma_long_series = sma_series(closes, ma_long)

    latest_close = closes[-1]
    latest_ma_short = ma_short_series[-1]
    latest_ma_long = ma_long_series[-1]

    if latest_ma_short is None or latest_ma_long is None:
        return {"is_bullish": False, "details": "MA calculation failed", "can_trade": False}

    above_ma_short = latest_close > latest_ma_short
    above_ma_long = latest_close > latest_ma_long
    ma_short_rising = ma_short_series[-1] > ma_short_series[-5] if len(ma_short_series) > 5 and ma_short_series[-5] is not None else False
    ma_long_rising = ma_long_series[-1] > ma_long_series[-5] if len(ma_long_series) > 5 and ma_long_series[-5] is not None else False
    ma_short_above_long = latest_ma_short > latest_ma_long

    conditions_met = sum([above_ma_short, above_ma_long, ma_short_rising, ma_short_above_long])
    is_bullish = conditions_met >= 3

    details_parts = []
    if above_ma_short:
        details_parts.append(f"Price above {ma_short}MA")
    else:
        details_parts.append(f"Price BELOW {ma_short}MA")
    if above_ma_long:
        details_parts.append(f"above {ma_long}MA")
    else:
        details_parts.append(f"BELOW {ma_long}MA")
    if ma_short_rising:
        details_parts.append(f"{ma_short}MA rising")
    if ma_short_above_long:
        details_parts.append(f"{ma_short}MA > {ma_long}MA")

    return {
        "is_bullish": is_bullish,
        "can_trade": conditions_met >= 2,
        "details": ", ".join(details_parts),
        "close": round(latest_close, 2),
        "ma_short": round(latest_ma_short, 2),
        "ma_long": round(latest_ma_long, 2),
    }


# ============================================================
# 第二部分：VCP 波動收斂型態
# ============================================================

def _find_local_extrema(values, span, find_min):
    indices = []
    n = len(values)
    for i in range(span, n - span):
        val = values[i]
        if val is None:
            continue
        extreme = True
        for j in range(1, span + 1):
            vp, vn = values[i - j], values[i + j]
            if vp is None or vn is None:
                extreme = False
                break
            if find_min:
                if vp <= val or vn <= val:
                    extreme = False
                    break
            else:
                if vp >= val or vn >= val:
                    extreme = False
                    break
        if extreme:
            indices.append(i)
    return indices


def detect_vcp(bars):
    config = _ensure_config()
    max_lookback = config.get("vcp_max_lookback", 120)
    min_contraction = config.get("vcp_min_contraction_pct", 0.5)
    tightness = config.get("vcp_range_tightness_pct", 0.03)
    volume_spike_threshold = config.get("volume_spike_threshold", 1.5)
    vol_ma_period = config.get("volume_ma_period", 50)

    n = len(bars)
    if n < 80:
        return False, None, False

    lookback = min(max_lookback, n - 10)
    segment = bars[-lookback:]

    highs = [b["h"] for b in segment]
    closes = [b["c"] for b in segment]
    volumes = [b["v"] for b in segment]

    peaks = _find_local_extrema(highs, 3, False)
    if len(peaks) < 3:
        return False, None, False

    troughs = []
    for i in range(1, len(peaks)):
        start, end = peaks[i - 1], peaks[i]
        if end > start + 3:
            seg_lows = [segment[j]["l"] for j in range(start, end + 1)]
            min_idx = start + seg_lows.index(min(seg_lows))
            troughs.append(min_idx)

    if len(troughs) < 2:
        return False, None, False

    corrections = []
    for i in range(len(troughs)):
        corr_peak = highs[peaks[i]]
        corr_trough = segment[troughs[i]]["l"]
        depth = (corr_peak - corr_trough) / corr_peak
        corrections.append(depth)

    is_contracting = True
    for i in range(1, len(corrections)):
        if corrections[i] > corrections[i - 1] * (1 + min_contraction):
            is_contracting = False
            break

    if not is_contracting:
        return False, None, False

    recent_20_highs = highs[-20:]
    recent_20_lows = [segment[i]["l"] for i in range(len(segment) - 20, len(segment))]
    range_pct = (max(recent_20_highs) - min(recent_20_lows)) / max(recent_20_highs)
    is_tight = range_pct <= tightness

    current_close = closes[-1]
    highest_peak = max(highs[i] for i in peaks)
    near_resistance = current_close >= highest_peak * 0.97

    vol_ma_series = volume_sma_series(volumes, vol_ma_period)
    avg_vol = vol_ma_series[-1] if vol_ma_series and vol_ma_series[-1] else 1
    recent_vol = sum(volumes[-3:]) / 3
    volume_spike = recent_vol > avg_vol * volume_spike_threshold

    if is_tight and near_resistance and volume_spike:
        return True, f"VCP breakout: {len(corrections)} contractions tightening to {range_pct:.1%}, vol {recent_vol/avg_vol:.1f}x avg", True
    elif is_tight and near_resistance:
        return True, f"VCP forming: {len(corrections)} contractions tightening to {range_pct:.1%}, near resistance ${highest_peak:.2f}", False

    return False, None, False


# ============================================================
# 第二部分：成交量確認
# ============================================================

def check_volume_spike(bars):
    config = _ensure_config()
    vol_ma_period = config.get("volume_ma_period", 50)
    spike_threshold = config.get("volume_spike_threshold", 1.5)

    volumes = [b["v"] for b in bars]
    if len(volumes) < vol_ma_period:
        return False, 1.0

    avg_vol = sum(volumes[-vol_ma_period:]) / vol_ma_period
    latest_vol = volumes[-1]
    ratio = latest_vol / avg_vol if avg_vol > 0 else 1.0

    return ratio >= spike_threshold, round(ratio, 2)


# ============================================================
# 第二部分：頭肩底型態 (Inverse Head & Shoulders)
# ============================================================

def detect_inverse_head_shoulders(bars):
    n = len(bars)
    if n < 60:
        return False, None, False

    lookback = min(80, n)
    segment = bars[-lookback:]
    lows = [b["l"] for b in segment]
    volumes = [b["v"] for b in segment]
    closes = [b["c"] for b in segment]

    troughs = _find_local_extrema(lows, 5, True)
    if len(troughs) < 3:
        return False, None, False

    troughs = [t for t in troughs if 10 < t < len(lows) - 10]

    best_match = None
    for a in range(len(troughs)):
        for b in range(a + 1, len(troughs)):
            for c in range(b + 1, len(troughs)):
                ls_idx, head_idx, rs_idx = troughs[a], troughs[b], troughs[c]
                if head_idx - ls_idx < 8 or rs_idx - head_idx < 8:
                    continue

                ls_level = lows[ls_idx]
                head_level = lows[head_idx]
                rs_level = lows[rs_idx]

                if head_level >= ls_level * 0.95:
                    continue
                if abs(ls_level - rs_level) / max(ls_level, rs_level) > 0.04:
                    continue

                neck_points = []
                for k in range(ls_idx, head_idx + 1):
                    neck_points.append(segment[k]["h"])
                neck1 = max(neck_points) if neck_points else 0
                neck_points = []
                for k in range(head_idx, rs_idx + 1):
                    neck_points.append(segment[k]["h"])
                neck2 = max(neck_points) if neck_points else 0
                neckline = max(neck1, neck2)

                current_price = closes[-1]
                if current_price > neckline * 0.97:
                    vol_ls = sum(volumes[ls_idx:ls_idx + 3]) / 3
                    vol_head = sum(volumes[head_idx:head_idx + 3]) / 3
                    vol_rs = sum(volumes[rs_idx:rs_idx + 3]) / 3
                    if vol_head < vol_ls or vol_rs < vol_head:
                        continue

                    score = (ls_level - head_level) / ls_level
                    best_match = (score, ls_idx, head_idx, rs_idx, neckline)

    if best_match is None:
        return False, None, False

    _, ls_idx, head_idx, rs_idx, neckline = best_match
    current_price = closes[-1]

    if current_price >= neckline:
        return True, f"Inverse H&S breakout: neckline ${neckline:.2f}, head ${lows[head_idx]:.2f}, current ${current_price:.2f}", True
    return True, f"Inverse H&S forming: neckline ${neckline:.2f}, approaching at ${current_price:.2f}", False


# ============================================================
# 第二部分：圓弧底 (Round Bottom)
# ============================================================

def detect_round_bottom(bars):
    n = len(bars)
    if n < 60:
        return False, None, False

    lookback = min(80, n)
    segment = bars[-lookback:]
    closes = [b["c"] for b in segment]
    lows = [b["l"] for b in segment]
    volumes = [b["v"] for b in segment]

    mid = lookback // 2
    left_lows = lows[:mid]
    right_lows = lows[mid:]

    left_min_idx = left_lows.index(min(left_lows))
    right_min_idx = right_lows.index(min(right_lows)) + mid

    if abs(left_min_idx - mid // 2) > mid // 3:
        return False, None, False
    if abs(right_min_idx - (mid + mid // 2)) > mid // 3:
        return False, None, False

    mid_low = min(lows[left_min_idx], lows[right_min_idx])
    left_high = closes[0]
    right_high = closes[-1]

    if mid_low >= left_high * 0.85:
        return False, None, False

    depth = (left_high - mid_low) / left_high
    if depth < 0.10:
        return False, None, False

    left_vol = sum(volumes[:mid]) / mid
    right_vol = sum(volumes[mid:]) / mid
    center_vol = sum(volumes[mid // 3:2 * mid // 3]) / (mid // 3)

    vol_u_shaped = center_vol < left_vol and right_vol > center_vol

    recovery_pct = (right_high - mid_low) / (left_high - mid_low) if left_high != mid_low else 0
    if recovery_pct > 0.85 and vol_u_shaped:
        return True, f"Round bottom completing: depth {depth:.1%}, recovery {recovery_pct:.1%}, U-volume", True
    elif recovery_pct > 0.6:
        return True, f"Round bottom forming: depth {depth:.1%}, recovery {recovery_pct:.1%}", False

    return False, None, False


# ============================================================
# 第二部分：MA 進場訊號（加入成交量驗證）
# ============================================================

def detect_ma_signal(bars, period=20):
    closes = [b["c"] for b in bars]
    volumes = [b["v"] for b in bars]
    n = len(closes)
    if n < period + 5:
        return False, None

    ma_series = sma_series(closes, period)
    vol_ma = volume_sma_series(volumes, 50)

    today_close = closes[-1]
    today_ma = ma_series[-1]
    if today_ma is None:
        return False, None

    yesterday_ma = ma_series[-2]
    day3_ma = ma_series[-4] if n > 4 else None

    today_above_ma = today_close > today_ma
    yesterday_below_ma = closes[-2] <= yesterday_ma if yesterday_ma is not None else True

    ma_turning_up = False
    if yesterday_ma is not None and today_ma > yesterday_ma:
        ma_turning_up = True
    if day3_ma is not None and today_ma > day3_ma:
        ma_turning_up = True

    avg_vol = vol_ma[-1] if vol_ma and vol_ma[-1] else 1
    today_vol = volumes[-1]
    vol_confirm = today_vol > avg_vol * 1.2
    vol_desc = f"with vol {today_vol/avg_vol:.1f}x avg" if vol_confirm else "low vol"

    if today_above_ma and yesterday_below_ma and ma_turning_up and vol_confirm:
        return True, f"Price crossed above {period}MA, MA turning up, {vol_desc}"

    if today_above_ma and ma_turning_up:
        return True, f"Price above {period}MA and MA slope is positive, {vol_desc}"

    return False, None


# ============================================================
# 背離偵測（共用）
# ============================================================

def _detect_bullish_divergence(price_values, ind_values, ind_name, lookback):
    recent_price = price_values[-lookback:]
    recent_ind = ind_values[-lookback:]

    price_mins = _find_local_extrema(recent_price, 3, True)
    if len(price_mins) < 2:
        return False, None

    sorted_mins = sorted(price_mins, key=lambda i: recent_price[i])

    for a in range(len(sorted_mins)):
        for b in range(a + 1, len(sorted_mins)):
            ia, ib = sorted_mins[a], sorted_mins[b]
            if abs(ib - ia) < 5:
                continue
            later_idx, earlier_idx = max(ia, ib), min(ia, ib)

            if recent_price[later_idx] >= recent_price[earlier_idx]:
                continue

            later_val = recent_ind[later_idx]
            earlier_val = recent_ind[earlier_idx]
            if later_val is None or earlier_val is None:
                continue
            if later_val > earlier_val:
                return True, f"{ind_name} bullish divergence: price lower low, {ind_name} higher low"

    return False, None


def detect_macd_divergence(bars, macd_data):
    closes = [b["c"] for b in bars]
    lookback = min(30, len(closes))
    return _detect_bullish_divergence(closes, macd_data["macd_line"], "MACD", lookback)


def detect_rsi_divergence(bars, rsi_values):
    closes = [b["c"] for b in bars]
    lookback = min(30, len(closes))
    return _detect_bullish_divergence(closes, rsi_values, "RSI", lookback)


# ============================================================
# W 底型態 (保留原功能)
# ============================================================

def detect_bottom_pattern(bars):
    closes = [b["c"] for b in bars]
    lows = [b["l"] for b in bars]
    highs = [b["h"] for b in bars]
    n = len(closes)

    if n < 40:
        return False, None, False

    lookback = min(40, n)
    recent_lows = lows[-lookback:]
    recent_highs = highs[-lookback:]

    low_mins = _find_local_extrema(recent_lows, 5, True)
    if len(low_mins) < 2:
        return False, None, False

    for a in range(len(low_mins)):
        for b in range(a + 1, len(low_mins)):
            idx_a, idx_b = low_mins[a], low_mins[b]
            if abs(idx_b - idx_a) < 10:
                continue
            low_a, low_b = recent_lows[idx_a], recent_lows[idx_b]
            if max(low_a, low_b) / min(low_a, low_b) >= 1.03:
                continue

            left, right = min(idx_a, idx_b), max(idx_a, idx_b)
            neckline = max(recent_highs[left:right + 1])
            current_price = closes[-1]

            if current_price <= neckline * 0.97:
                continue
            if current_price >= neckline:
                return True, f"W-bottom breakout: neckline at ${neckline:.2f}, current ${current_price:.2f}", True
            return True, f"W-bottom forming: neckline at ${neckline:.2f}, approaching at ${current_price:.2f}", False

    return False, None, False


def find_swing_low(bars, lookback=20):
    if not bars:
        return None
    return min(b["l"] for b in bars[-lookback:])


# ============================================================
# 第四部分：出場訊號（爆量滯漲、趨勢線跌破）
# ============================================================

def check_distribution_signal(bars):
    config = _ensure_config()
    dist_threshold = config.get("distribution_volume_threshold", 2.0)
    vol_ma_period = config.get("volume_ma_period", 50)

    n = len(bars)
    if n < vol_ma_period:
        return False, None

    volumes = [b["v"] for b in bars]
    avg_vol = sum(volumes[-vol_ma_period:]) / vol_ma_period

    recent_bars = bars[-5:]
    for i in range(len(recent_bars)):
        b = recent_bars[i]
        vol = b["v"]
        if vol <= avg_vol * dist_threshold:
            continue

        open_p, close_p, high_p, low_p = b["o"], b["c"], b["h"], b["l"]
        body = abs(close_p - open_p)
        upper_shadow = high_p - max(open_p, close_p)
        total_range = high_p - low_p

        is_bearish = close_p < open_p
        has_long_upper_shadow = upper_shadow > body * 1.5 and total_range > 0
        is_small_body = body < total_range * 0.3 and total_range > 0

        if is_bearish and has_long_upper_shadow:
            return True, f"Distribution: bearish candle w/ long upper shadow on {vol/avg_vol:.1f}x avg vol"
        if is_bearish and is_small_body and vol > avg_vol * dist_threshold:
            return True, f"Distribution: heavy selling on {vol/avg_vol:.1f}x avg vol"

    return False, None


def check_trendline_break(bars):
    n = len(bars)
    if n < 40:
        return False, None

    lookback = min(40, n)
    segment = bars[-lookback:]
    lows = [b["l"] for b in segment]
    closes = [b["c"] for b in segment]
    volumes = [b["v"] for b in segment]

    troughs = _find_local_extrema(lows, 4, True)
    if len(troughs) < 3:
        return False, None

    slope_sum = 0
    slope_count = 0
    for i in range(1, len(troughs)):
        dt = troughs[i] - troughs[i - 1]
        if dt <= 0:
            continue
        slope_sum += (lows[troughs[i]] - lows[troughs[i - 1]]) / dt
        slope_count += 1

    if slope_count < 2:
        return False, None

    avg_slope = slope_sum / slope_count

    last_trough_idx = troughs[-1]
    x_dist = len(lows) - 1 - last_trough_idx
    if x_dist <= 3:
        return False, None

    trend_value = lows[last_trough_idx] + avg_slope * x_dist
    current_close = closes[-1]

    if current_close < trend_value * 0.99:
        vol_ma = sum(volumes[-50:]) / min(50, len(volumes))
        latest_vol = volumes[-1]
        if latest_vol > vol_ma * 1.3:
            return True, f"Trendline broken: price ${current_close:.2f} below trend ${trend_value:.2f} on above-avg vol"
        return True, f"Trendline broken: price ${current_close:.2f} below trend ${trend_value:.2f}"

    return False, None


def check_trailing_stop_trigger(bars, entry_price):
    config = _ensure_config()
    ma_short_period = config.get("trailing_stop_ma_short", 10)
    ma_mid_period = config.get("trailing_stop_ma_mid", 20)

    closes = [b["c"] for b in bars]

    ma10_series = sma_series(closes, ma_short_period)
    ma20_series = sma_series(closes, ma_mid_period)

    latest_close = closes[-1]
    latest_ma10 = ma10_series[-1]
    latest_ma20 = ma20_series[-1]

    triggers = []

    if latest_ma10 is not None and latest_close < latest_ma10:
        if entry_price and latest_close > entry_price:
            triggers.append(f"Close ${latest_close:.2f} below {ma_short_period}MA ${latest_ma10:.2f} (profit-running)")

    if latest_ma20 is not None and latest_close < latest_ma20:
        triggers.append(f"Close ${latest_close:.2f} below {ma_mid_period}MA ${latest_ma20:.2f} (trend broken)")

    if triggers:
        return True, " | ".join(triggers)

    return False, None


# ============================================================
# 相對強度（Serenity 動能選股核心：只買贏過大盤的領漲股）
# ============================================================

_benchmark_cache = {"ts": 0.0, "bars": None, "sym": None}


def _benchmark_return(lookback_days, benchmark="SPY", ttl=600):
    import time as _time
    now = _time.time()
    if (_benchmark_cache["bars"] is None or _benchmark_cache["sym"] != benchmark
            or now - _benchmark_cache["ts"] > ttl):
        _benchmark_cache["bars"] = get_bars(benchmark, limit=lookback_days + 40)
        _benchmark_cache["ts"] = now
        _benchmark_cache["sym"] = benchmark
    bars = _benchmark_cache["bars"]
    if not bars or len(bars) < lookback_days + 1:
        return None
    past = bars[-(lookback_days + 1)]["c"]
    latest = bars[-1]["c"]
    if past <= 0:
        return None
    return (latest - past) / past * 100.0


def relative_strength(bars, lookback_days=None, benchmark=None):
    """Stock return minus benchmark return over `lookback_days`.

    Positive = the stock is outperforming the market (a leader). Returns None
    when there isn't enough data to judge.
    """
    config = _ensure_config()
    if lookback_days is None:
        lookback_days = config.get("relative_strength_lookback_days", 63)
    if benchmark is None:
        benchmark = config.get("market_index", "SPY")

    if not bars or len(bars) < lookback_days + 1:
        return None
    past = bars[-(lookback_days + 1)]["c"]
    latest = bars[-1]["c"]
    if past <= 0:
        return None
    stock_ret = (latest - past) / past * 100.0

    bench_ret = _benchmark_return(lookback_days, benchmark)
    if bench_ret is None:
        return None
    return round(stock_ret - bench_ret, 2)


# ============================================================
# 主分析函數
# ============================================================

def analyze_technicals(symbol):
    cfg = _ensure_config()
    vcp_lookback = cfg.get("vcp_max_lookback", 120)
    request_limit = max(120, vcp_lookback + 30)
    bars = get_bars(symbol, limit=request_limit)

    if not bars or len(bars) < 30:
        return {
            "symbol": symbol,
            "error": f"Insufficient data: {len(bars)} bars available",
            "signals": [],
            "price": None,
            "swing_low": None,
            "atr": None,
        }

    closes = [b["c"] for b in bars]
    latest_price = closes[-1]

    macd_data = calculate_macd(closes)
    rsi_values = calculate_rsi(closes)
    atr_values = calculate_atr(bars)
    latest_atr = atr_values[-1]
    latest_rsi = rsi_values[-1]

    ma_val = sma(closes, 20)

    ma_signal, ma_desc = detect_ma_signal(bars, 20)
    macd_div, macd_desc = detect_macd_divergence(bars, macd_data)
    rsi_div, rsi_desc = detect_rsi_divergence(bars, rsi_values)
    bottom, bottom_desc, bottom_confirmed = detect_bottom_pattern(bars)

    vcp, vcp_desc, vcp_confirmed = detect_vcp(bars)
    ihs, ihs_desc, ihs_confirmed = detect_inverse_head_shoulders(bars)
    round_bot, round_desc, round_confirmed = detect_round_bottom(bars)

    vol_spike, vol_ratio = check_volume_spike(bars)

    dist_signal, dist_desc = check_distribution_signal(bars)
    tl_break, tl_desc = check_trendline_break(bars)

    stock_trend = check_stock_trend(bars)
    momentum = check_momentum(bars)
    bearish, bearish_desc = detect_bearish_reversal(bars)

    swing_low = find_swing_low(bars, 20)
    rs = relative_strength(bars)

    # Chart patterns can be "forming" (unconfirmed, no volume/price-through
    # confirmation yet) or a confirmed "breakout". Only confirmed patterns
    # count as full signals; forming ones go to watch_signals so they don't
    # inflate entry_ready with what is effectively a possible false breakout.
    signals = []
    watch_signals = []
    if ma_signal:
        signals.append(ma_desc)
    if macd_div:
        signals.append(macd_desc)
    if rsi_div:
        signals.append(rsi_desc)
    if bottom:
        (signals if bottom_confirmed else watch_signals).append(bottom_desc)
    if vcp:
        (signals if vcp_confirmed else watch_signals).append(vcp_desc)
    if ihs:
        (signals if ihs_confirmed else watch_signals).append(ihs_desc)
    if round_bot:
        (signals if round_confirmed else watch_signals).append(round_desc)

    short_signals = []
    if bearish:
        short_signals.append(bearish_desc)

    exit_signals = []
    if dist_signal:
        exit_signals.append(dist_desc)
    if tl_break:
        exit_signals.append(tl_desc)

    can_long = stock_trend.get("can_long", True)
    can_short = stock_trend.get("can_short", False) and len(short_signals) >= 1

    return {
        "symbol": symbol,
        "error": None,
        "price": latest_price,
        "volume": bars[-1]["v"],
        "ma20": round(ma_val, 2) if ma_val else None,
        "rsi14": round(latest_rsi, 2) if latest_rsi is not None else None,
        "atr14": round(latest_atr, 2) if latest_atr is not None else None,
        "swing_low": round(swing_low, 2) if swing_low else None,
        "relative_strength": rs,
        "signals": signals,
        "watch_signals": watch_signals,
        "short_signals": short_signals,
        "entry_ready": len(signals) >= 2 and can_long,
        "short_ready": len(short_signals) >= 2 and can_short,
        "can_long": can_long,
        "can_short": can_short,
        "trend": stock_trend,
        "momentum": momentum,
        "exit_signals": exit_signals,
        "should_exit": len(exit_signals) >= 1,
        "volume_spike": vol_spike,
        "volume_ratio": vol_ratio,
        "bars": bars,
        "atr_values": atr_values,
        "rsi_values": rsi_values,
    }


def analyze_exit_signals(bars, entry_price=None):
    dist_signal, dist_desc = check_distribution_signal(bars)
    tl_break, tl_desc = check_trendline_break(bars)
    trailing_triggered, trailing_desc = check_trailing_stop_trigger(bars, entry_price)

    signals = []
    if dist_signal:
        signals.append(dist_desc)
    if tl_break:
        signals.append(tl_desc)
    if trailing_triggered:
        signals.append(trailing_desc)

    return {
        "should_exit": len(signals) > 0,
        "signals": signals,
        "distribution": dist_signal,
        "trendline_break": tl_break,
        "trailing_stop": trailing_triggered,
    }


if __name__ == "__main__":
    print(json.dumps(check_market_trend(), indent=2, default=str))
    print("---")
    result = analyze_technicals("NVDA")
    clean = {k: v for k, v in result.items() if k not in ("bars", "atr_values", "rsi_values")}
    print(json.dumps(clean, indent=2, default=str))