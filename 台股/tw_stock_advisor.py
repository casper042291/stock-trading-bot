"""台股推薦系統（完全獨立，跟美股自動交易系統零耦合）。

不 import bot_ta.py / bot_fundamental.py / bot_risk.py / trade_bot.py 任何一個
——技術指標、型態偵測、基本面評分、停損計算全部在這個檔案裡重新實作一份。
資料來源是 yfinance（Yahoo Finance 對台股 .TW / .TWO 代碼的支援）。

這是唯讀的「推薦清單」工具：不下單、不碰任何帳戶、不寫入美股系統的
bot_config.json / bot_state.json。策略邏輯沿用原本美股版的精神——
趨勢過濾、動能背離、型態偵測、量能確認、基本面評分——但參數與判斷
獨立設定，之後要調整台股這邊完全不會影響美股自動交易。

已知限制：新聞情緒分析用不到（台股沒有對應的免費新聞 API），只用
技術面 + 基本面。

用法：
    python tw_stock_advisor.py                  # 掃描預設股票池
    python tw_stock_advisor.py 2330.TW 2317.TW   # 只分析指定股票
"""
import json
import os
import sys
import time

# Windows console default codepage (cp950/Big5) can't encode every character
# we might print; force UTF-8 stdout so Chinese output never crashes the run
# regardless of which terminal/codepage launches this script.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    import yfinance as yf
except ImportError:
    yf = None


# ============================================================
# 設定（獨立於美股系統的 bot_config.json）
# ============================================================

TW_BENCHMARK = "0050.TW"          # 大盤基準：元大台灣50 ETF
LOOKBACK_DAYS = 200                # 抓幾天日K
RS_LOOKBACK_DAYS = 63               # 相對強度回看天數
MA_TREND_SHORT = 20
MA_TREND_MID = 50
MA_TREND_LONG = 200
RSI_PERIOD = 14
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
ATR_PERIOD = 14
VOLUME_MA_PERIOD = 50
VOLUME_SPIKE_THRESHOLD = 1.5
DIVERGENCE_LOOKBACK = 30
MIN_SIGNAL_DIVERSITY = 2            # 至少跨幾個訊號類別才算「進場條件符合」
MAX_PE_RATIO = 35                   # 本益比上限（參考台積電目前約33倍），超過視為偏貴
ABSOLUTE_STOP_PCT = 0.08             # 台股常見的較寬停損（漲跌幅本身有限制）
FUNDAMENTAL_MIN_SCORE = 5

# 手動列的備用股票池，只在 tw_universe.json 不存在時使用（例如還沒跑過
# build_tw_universe.py）。這份清單是憑既有知識手動整理的，沒有經過官方
# 資料驗證——正式股票池請跑 build_tw_universe.py 產生 tw_universe.json，
# 那份是從證交所官方 OpenAPI 資料、依每個產業別實收資本額排序選出來的，
# 有憑有據，涵蓋全部33個產業別、165檔。
_FALLBACK_UNIVERSE = [
    "2330.TW", "2303.TW", "2454.TW", "3711.TW", "2379.TW", "3034.TW",
    "2408.TW", "2344.TW", "3037.TW", "2449.TW", "3661.TW", "3529.TW",
    "6488.TW", "3008.TW",
    "2317.TW", "2382.TW", "2357.TW", "2377.TW", "2356.TW", "2324.TW",
    "2352.TW", "4938.TW", "3231.TW", "2409.TW", "3481.TW", "2308.TW",
    "2327.TW", "6669.TW", "2385.TW",
    "2881.TW", "2882.TW", "2891.TW", "2886.TW", "2884.TW", "2885.TW",
    "2887.TW", "2890.TW", "2892.TW", "5880.TW", "2880.TW", "2801.TW",
    "2412.TW", "3045.TW", "4904.TW",
    "1301.TW", "1303.TW", "1326.TW", "6505.TW", "2002.TW", "1101.TW",
    "1102.TW",
    "2603.TW", "2609.TW", "2615.TW",
    "2912.TW", "1216.TW", "9910.TW", "9914.TW", "2207.TW", "9945.TW",
    "2201.TW",
]

_UNIVERSE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tw_universe.json")


def _load_universe():
    """優先讀 build_tw_universe.py 產生的 tw_universe.json（證交所官方資料，
    依產業別實收資本額排序，165檔涵蓋全部33個產業別）。檔案不存在時退回
    手動整理的備用清單，並印出提醒。"""
    if os.path.exists(_UNIVERSE_FILE):
        try:
            with open(_UNIVERSE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            symbols = [c["symbol"] for c in data if c.get("symbol")]
            if symbols:
                return symbols
        except Exception:
            pass
    print(f"[提醒] 找不到 {_UNIVERSE_FILE}，使用手動整理的備用股票池（未經官方資料驗證）。"
          f"建議先執行: python build_tw_universe.py")
    return _FALLBACK_UNIVERSE


TW_STOCK_UNIVERSE = _load_universe()


# ============================================================
# 資料層：yfinance
# ============================================================

_bars_cache = {}
_info_cache = {}


def get_bars(symbol, period="1y"):
    """回傳 [{'o','h','l','c','v'}, ...]（舊到新排序）。失敗回傳 []。"""
    if yf is None:
        return []
    if symbol in _bars_cache:
        return _bars_cache[symbol]
    bars = []
    try:
        hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
        if hist is not None and not hist.empty:
            for _, row in hist.iterrows():
                if any(row.get(k) is None for k in ("Open", "High", "Low", "Close")):
                    continue
                bars.append({
                    "o": float(row["Open"]),
                    "h": float(row["High"]),
                    "l": float(row["Low"]),
                    "c": float(row["Close"]),
                    "v": float(row.get("Volume") or 0),
                })
    except Exception:
        bars = []
    _bars_cache[symbol] = bars
    return bars


def get_fundamental_info(symbol):
    if yf is None:
        return {"error": "yfinance not installed"}
    if symbol in _info_cache:
        return _info_cache[symbol]
    info = {"error": "no data"}
    try:
        raw = yf.Ticker(symbol).info
        if raw and (raw.get("marketCap") is not None or raw.get("trailingPegRatio") is not None):
            info = {
                "symbol": symbol,
                "name": raw.get("shortName") or raw.get("longName", symbol),
                "sector": raw.get("sector", "N/A"),
                "industry": raw.get("industry", "N/A"),
                "pe_ratio": raw.get("trailingPE"),
                "revenue_growth": raw.get("revenueGrowth"),
                "earnings_growth": raw.get("earningsQuarterlyGrowth") or raw.get("earningsGrowth"),
                "profit_margin": raw.get("profitMargins"),
                "roe": raw.get("returnOnEquity"),
                "institutional_ownership": raw.get("heldPercentInstitutions"),
                "analyst_rating": raw.get("recommendationKey"),
            }
    except Exception as e:
        info = {"error": str(e)}
    _info_cache[symbol] = info
    return info


# ============================================================
# 技術指標（獨立實作，數學上跟美股版一致但完全分開的程式碼）
# ============================================================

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


def calculate_rsi(closes, period=RSI_PERIOD):
    n = len(closes)
    if n < period + 1:
        return [None] * n
    gains, losses = [], []
    for i in range(1, n):
        change = closes[i] - closes[i - 1]
        gains.append(change if change > 0 else 0)
        losses.append(abs(change) if change < 0 else 0)

    rsi = [None] * n
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def _val(ag, al):
        return 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))

    rsi[period] = _val(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi[i + 1] = _val(avg_gain, avg_loss)
    return rsi


def calculate_macd(closes, fast=MACD_FAST, slow=MACD_SLOW, signal=MACD_SIGNAL):
    n = len(closes)
    if n < slow + signal:
        return {"macd_line": [None] * n, "signal_line": [None] * n}

    ema_fast = ema_series(closes, fast)
    ema_slow = ema_series(closes, slow)

    macd_line = [None] * n
    valid = []
    for i in range(n):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            macd_line[i] = ema_fast[i] - ema_slow[i]
            valid.append(macd_line[i])

    signal_line = [None] * n
    if len(valid) >= signal:
        sig_ema = ema_series(valid, signal)
        offset = n - len(valid)
        for i, v in enumerate(sig_ema):
            if v is not None:
                signal_line[offset + i] = v

    return {"macd_line": macd_line, "signal_line": signal_line}


def calculate_atr(bars, period=ATR_PERIOD):
    n = len(bars)
    if n < period + 1:
        return [None] * n
    tr = [None] * n
    for i in range(1, n):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
    atr = [None] * n
    atr[period] = sum(v for v in tr[1:period + 1]) / period
    for i in range(period + 1, n):
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
    return atr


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
            if find_min and (vp <= val or vn <= val):
                extreme = False
                break
            if not find_min and (vp >= val or vn >= val):
                extreme = False
                break
        if extreme:
            indices.append(i)
    return indices


def detect_bullish_divergence(price_values, ind_values, ind_name, lookback=DIVERGENCE_LOOKBACK):
    recent_price = price_values[-lookback:]
    recent_ind = ind_values[-lookback:]
    mins = _find_local_extrema(recent_price, 3, True)
    if len(mins) < 2:
        return False, None
    sorted_mins = sorted(mins, key=lambda i: recent_price[i])
    for a in range(len(sorted_mins)):
        for b in range(a + 1, len(sorted_mins)):
            ia, ib = sorted_mins[a], sorted_mins[b]
            if abs(ib - ia) < 5:
                continue
            later, earlier = max(ia, ib), min(ia, ib)
            if recent_price[later] >= recent_price[earlier]:
                continue
            lv, ev = recent_ind[later], recent_ind[earlier]
            if lv is None or ev is None:
                continue
            if lv > ev:
                return True, f"{ind_name}底背離：價格創新低但{ind_name}未創新低"
    return False, None


def detect_w_bottom(bars, lookback=40):
    closes = [b["c"] for b in bars]
    lows = [b["l"] for b in bars]
    highs = [b["h"] for b in bars]
    n = len(closes)
    if n < lookback:
        return False, None
    recent_lows = lows[-lookback:]
    recent_highs = highs[-lookback:]
    low_mins = _find_local_extrema(recent_lows, 5, True)
    if len(low_mins) < 2:
        return False, None
    for a in range(len(low_mins)):
        for b in range(a + 1, len(low_mins)):
            ia, ib = low_mins[a], low_mins[b]
            if abs(ib - ia) < 10:
                continue
            la, lb = recent_lows[ia], recent_lows[ib]
            if max(la, lb) / min(la, lb) >= 1.03:
                continue
            left, right = min(ia, ib), max(ia, ib)
            neckline = max(recent_highs[left:right + 1])
            price = closes[-1]
            if price <= neckline * 0.97:
                continue
            if price >= neckline:
                return True, f"W底突破：頸線 ${neckline:.2f}，現價 ${price:.2f}"
            return True, f"W底成形中：頸線 ${neckline:.2f}，接近 ${price:.2f}"
    return False, None


def check_trend(bars):
    closes = [b["c"] for b in bars]
    n = len(closes)
    if n < MA_TREND_MID + 5:
        return {"trend": "unknown", "score": 0}

    ma_s = sma(closes, MA_TREND_SHORT)
    ma_m = sma(closes, MA_TREND_MID)
    ma_l = sma(closes, MA_TREND_LONG) if n >= MA_TREND_LONG else None
    price = closes[-1]

    above_s = price > ma_s if ma_s else False
    above_m = price > ma_m if ma_m else False
    above_l = price > ma_l if ma_l else None

    score = int(above_s) + 2 * int(above_m) + (int(above_l) if above_l else 0)
    if score >= 3:
        trend = "上升趨勢"
    elif score >= 1:
        trend = "盤整"
    else:
        trend = "下降趨勢"

    return {"trend": trend, "score": score, "ma20": ma_s, "ma50": ma_m, "ma200": ma_l}


def check_volume_spike(bars, period=VOLUME_MA_PERIOD, threshold=VOLUME_SPIKE_THRESHOLD):
    volumes = [b["v"] for b in bars]
    if len(volumes) < period:
        return False, 1.0
    avg = sum(volumes[-period:]) / period
    latest = volumes[-1]
    ratio = latest / avg if avg > 0 else 1.0
    return ratio >= threshold, round(ratio, 2)


def relative_strength(bars, lookback_days=RS_LOOKBACK_DAYS, benchmark=TW_BENCHMARK):
    if not bars or len(bars) < lookback_days + 1:
        return None
    past, latest = bars[-(lookback_days + 1)]["c"], bars[-1]["c"]
    if past <= 0:
        return None
    stock_ret = (latest - past) / past * 100.0

    bench_bars = get_bars(benchmark)
    if not bench_bars or len(bench_bars) < lookback_days + 1:
        return None
    bpast, blatest = bench_bars[-(lookback_days + 1)]["c"], bench_bars[-1]["c"]
    if bpast <= 0:
        return None
    bench_ret = (blatest - bpast) / bpast * 100.0
    return round(stock_ret - bench_ret, 2)


def classify_signal(desc):
    """把訊號歸類，避免同源訊號（如 MACD/RSI 背離）重複計分。"""
    if "背離" in desc or "MACD" in desc or "RSI" in desc:
        return "momentum"
    if "底" in desc or "頸線" in desc:
        return "pattern"
    if "均線" in desc or "趨勢" in desc:
        return "trend"
    return "other"


def check_pe_ratio(pe, max_pe=MAX_PE_RATIO):
    """回傳 (ok, label)。None（查不到）視為未知、不擋單但標示 n/a；
    負值代表公司虧損（EPS為負），視為不通過；超過門檻視為偏貴。"""
    if pe is None:
        return True, "n/a"
    if pe <= 0:
        return False, f"虧損中(PE={pe:.1f})"
    if pe > max_pe:
        return False, f"偏貴(PE={pe:.1f}>{max_pe})"
    return True, f"{pe:.1f}"


def suggested_stop_loss(bars, entry_price, atr_values=None):
    """簡化版停損建議：近期低點緩衝、ATR停損、絕對停損，取離現價最近但
    有效的一個。"""
    candidates = [("絕對停損 8%", entry_price * (1 - ABSOLUTE_STOP_PCT))]
    if len(bars) >= 20:
        swing_low = min(b["l"] for b in bars[-20:])
        candidates.append(("近期低點緩衝2%", swing_low * 0.98))
    if atr_values and atr_values[-1]:
        candidates.append(("2倍ATR", entry_price - 2 * atr_values[-1]))

    valid = [(m, p) for m, p in candidates if p < entry_price]
    if not valid:
        return entry_price * (1 - ABSOLUTE_STOP_PCT), "絕對停損 8%"
    valid.sort(key=lambda x: x[1], reverse=True)  # 離現價最近的優先
    return valid[0][1], valid[0][0]


# ============================================================
# 基本面評分（獨立實作）
# ============================================================

def score_fundamental(info):
    if info.get("error"):
        return None
    eps_growth = info.get("earnings_growth")
    rev_growth = info.get("revenue_growth")
    inst_pct = info.get("institutional_ownership")
    margin = info.get("profit_margin")
    roe = info.get("roe")
    rating = info.get("analyst_rating")

    score = 0
    if eps_growth is not None and eps_growth >= 0.20:
        score += 3
    if rev_growth is not None and rev_growth >= 0.20:
        score += 3
    if inst_pct is not None and inst_pct >= 0.50:
        score += 2
    if margin is not None and margin > 0.10:
        score += 1
    if roe is not None and roe > 0.15:
        score += 1
    if rating in ("buy", "strong_buy"):
        score += 1
    return score


# ============================================================
# 綜合分析
# ============================================================

def analyze_stock(symbol):
    bars = get_bars(symbol)
    if not bars or len(bars) < 60:
        return {"symbol": symbol, "error": f"資料不足（{len(bars)} 筆）"}

    closes = [b["c"] for b in bars]
    price = closes[-1]

    trend = check_trend(bars)
    rsi_values = calculate_rsi(closes)
    macd_data = calculate_macd(closes)
    atr_values = calculate_atr(bars)
    vol_spike, vol_ratio = check_volume_spike(bars)
    rs = relative_strength(bars)

    signals = []

    # 均線訊號
    ma20_series = sma_series(closes, MA_TREND_SHORT)
    if ma20_series[-1] and ma20_series[-2]:
        if closes[-1] > ma20_series[-1] and ma20_series[-1] > ma20_series[-2]:
            vol_desc = f"，量{vol_ratio:.1f}倍均量" if vol_spike else ""
            signals.append(f"站上20日均線且均線向上{vol_desc}")

    # MACD / RSI 背離
    macd_div, macd_desc = detect_bullish_divergence(closes, macd_data["macd_line"], "MACD")
    if macd_div:
        signals.append(macd_desc)
    rsi_div, rsi_desc = detect_bullish_divergence(closes, rsi_values, "RSI")
    if rsi_div:
        signals.append(rsi_desc)

    # W底型態
    wbot, wbot_desc = detect_w_bottom(bars)
    if wbot:
        signals.append(wbot_desc)

    info = get_fundamental_info(symbol)
    fscore = score_fundamental(info)
    pe_ratio = info.get("pe_ratio")
    pe_ok, pe_label = check_pe_ratio(pe_ratio)

    categories = {classify_signal(s) for s in signals}
    diversity = len(categories - {"other"})

    stop_price, stop_method = suggested_stop_loss(bars, price, atr_values)

    return {
        "symbol": symbol,
        "name": info.get("name", symbol) if not info.get("error") else symbol,
        "price": round(price, 2),
        "trend": trend["trend"],
        "trend_score": trend["score"],
        "rsi14": round(rsi_values[-1], 1) if rsi_values[-1] is not None else None,
        "relative_strength": rs,
        "volume_ratio": vol_ratio,
        "signals": signals,
        "signal_diversity": diversity,
        "fundamental_score": fscore,
        "pe_ratio": pe_ratio,
        "pe_ok": pe_ok,
        "pe_label": pe_label,
        "suggested_stop": round(stop_price, 2),
        "stop_method": stop_method,
        "entry_ready": (
            len(signals) >= 2 and diversity >= MIN_SIGNAL_DIVERSITY
            and trend["score"] >= 1 and pe_ok
        ),
    }


def screen_recommendations(universe=None, top_n=15, min_fundamental_score=None, verbose=True):
    if universe is None:
        universe = TW_STOCK_UNIVERSE

    results, errors = [], 0
    for i, symbol in enumerate(universe):
        if verbose and i > 0 and i % 10 == 0:
            print(f"  ... 已掃描 {i}/{len(universe)}（{len(results)} 檔候選，{errors} 檔失敗）")
        r = analyze_stock(symbol)
        if r.get("error"):
            errors += 1
            continue
        if min_fundamental_score is not None:
            if r["fundamental_score"] is None or r["fundamental_score"] < min_fundamental_score:
                continue
        results.append(r)
        time.sleep(0.15)

    results.sort(
        key=lambda r: (r["entry_ready"], r["signal_diversity"], len(r["signals"]), r["fundamental_score"] or 0),
        reverse=True,
    )

    if verbose:
        print(f"\n{'=' * 78}")
        print(f"  台股推薦清單（掃描 {len(universe)} 檔，{len(results)} 檔有效，{errors} 檔失敗）")
        print(f"{'=' * 78}")
        for rank, r in enumerate(results[:top_n], 1):
            ready = "符合進場條件" if r["entry_ready"] else "尚未符合"
            rs = f"{r['relative_strength']:+.1f}%" if r["relative_strength"] is not None else "n/a"
            fscore = r["fundamental_score"] if r["fundamental_score"] is not None else "n/a"
            print(f"\n  {rank:2d}. {r['symbol']:10s} {r['name'][:20]:20s} ${r['price']:.2f}  [{ready}]")
            print(f"      趨勢:{r['trend']}({r['trend_score']}) RSI:{r['rsi14']} RS:{rs:>8s} "
                  f"本益比:{r['pe_label']} 基本面分數:{fscore} "
                  f"建議停損:${r['suggested_stop']:.2f} ({r['stop_method']})")
            for s in r["signals"]:
                print(f"      -> {s}")
        print(f"\n{'=' * 78}")

    return results


if __name__ == "__main__":
    if yf is None:
        print("ERROR: 未安裝 yfinance，請先執行: pip install yfinance")
        sys.exit(1)

    args = sys.argv[1:]
    if args:
        symbols = [s.upper() if s.upper().endswith((".TW", ".TWO")) else s.upper() + ".TW" for s in args]
        screen_recommendations(universe=symbols, top_n=len(symbols))
    else:
        screen_recommendations(min_fundamental_score=FUNDAMENTAL_MIN_SCORE)
