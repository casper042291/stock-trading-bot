import requests
import os
import json
import re
from datetime import datetime, timedelta, timezone

NEWS_URL = "https://data.alpaca.markets/v1beta1/news"
API_KEY = os.environ["APCA_API_KEY_ID"]
API_SECRET = os.environ["APCA_API_SECRET_KEY"]
HEADERS = {"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET}

_config = None
_pos_words_cache = None
_neg_words_cache = None


def _ensure_config():
    global _config, _pos_words_cache, _neg_words_cache
    if _config is None:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_config.json")
        with open(config_path, "r", encoding="utf-8") as f:
            _config = json.load(f)
        _pos_words_cache = frozenset(w.lower() for w in _config.get("sentiment_keywords_positive", []))
        _neg_words_cache = frozenset(w.lower() for w in _config.get("sentiment_keywords_negative", []))


def load_config():
    _ensure_config()
    return _config


def fetch_news(symbol, limit=20):
    try:
        params = {"symbols": symbol, "limit": limit, "sort": "desc"}
        r = requests.get(NEWS_URL, headers=HEADERS, params=params, timeout=10)
        if r.status_code == 200:
            data = r.json()
            return data.get("news", [])
    except Exception:
        pass
    return []


def score_text(text):
    if not text:
        return 0.0
    _ensure_config()

    text_lower = text.lower()
    tokens = set(re.findall(r'\w+', text_lower))

    pos_count = len(tokens & _pos_words_cache)
    neg_count = len(tokens & _neg_words_cache)

    total = pos_count + neg_count
    if total == 0:
        return 0.0
    return (pos_count - neg_count) / total


def analyze_sentiment(symbol):
    _ensure_config()

    news_items = fetch_news(symbol, limit=20)

    if not news_items:
        return {"symbol": symbol, "sentiment_score": 0.0, "signal": None, "news_count": 0, "summary": "No recent news found"}

    scores = []
    headlines = []
    recent_7d = 0
    recent_3d = 0
    cutoff_7d = datetime.now(timezone.utc) - timedelta(days=7)
    cutoff_3d = datetime.now(timezone.utc) - timedelta(days=3)

    for item in news_items:
        headline = item.get("headline", "")
        summary = item.get("summary", "")
        text = f"{headline} {summary}" if summary else headline
        score = score_text(text)
        scores.append(score)
        if score < -0.3:
            headlines.append(f"NEG: {headline}")
        elif score > 0.3:
            headlines.append(f"POS: {headline}")

        created = item.get("created_at", "")
        if created:
            try:
                dt = datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")
                if dt > cutoff_7d:
                    recent_7d += 1
                if dt > cutoff_3d:
                    recent_3d += 1
            except Exception:
                pass

    avg_sentiment = sum(scores) / len(scores) if scores else 0.0

    signal = None
    if avg_sentiment <= -0.3:
        signal = "bearish_news"
        summary = f"Bearish news sentiment ({avg_sentiment:.2f}), {recent_3d} articles in 3 days"
    elif avg_sentiment >= 0.3:
        signal = "bullish_news"
        summary = f"Bullish news sentiment ({avg_sentiment:.2f}), {recent_3d} articles in 3 days"
    else:
        summary = f"Neutral sentiment ({avg_sentiment:.2f})"

    return {
        "symbol": symbol,
        "sentiment_score": round(avg_sentiment, 3),
        "signal": signal,
        "news_count": len(news_items),
        "recent_3d": recent_3d,
        "recent_7d": recent_7d,
        "key_headlines": headlines[:5],
        "summary": summary,
    }


def detect_sentiment_divergence(symbol, bars):
    if not bars or len(bars) < 5:
        return False, None

    sentiment = analyze_sentiment(symbol)

    closes = [b["c"] for b in bars]
    price_change_5d = (closes[-1] - closes[-5]) / closes[-5] * 100 if len(closes) >= 5 else 0
    price_change_3d = (closes[-1] - closes[-3]) / closes[-3] * 100 if len(closes) >= 3 else 0

    sentiment_score = sentiment["sentiment_score"]
    signal = sentiment["signal"]

    if signal == "bearish_news" and price_change_5d > -2.0:
        return True, (
            f"Bad news no drop: sentiment={sentiment_score:.2f}, "
            f"5d price change={price_change_5d:.1f}% - selling exhaustion likely"
        )

    if signal == "bullish_news" and price_change_5d < -3.0:
        return True, (
            f"Good news no rise: sentiment={sentiment_score:.2f}, "
            f"5d price change={price_change_5d:.1f}% - potential capitulation/washout"
        )

    if signal == "bearish_news" and price_change_3d > 0:
        return True, (
            f"Bearish news but price rising: sentiment={sentiment_score:.2f}, "
            f"3d price change={price_change_3d:.1f}% - selling pressure exhausted"
        )

    return False, None


if __name__ == "__main__":
    print(json.dumps(analyze_sentiment("NVDA"), indent=2, default=str))