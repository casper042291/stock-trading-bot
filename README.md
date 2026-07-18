# stock-trading-bot

A modular research system for studying rule-based equity trading strategies, covering
US equities (Alpaca) and Taiwan equities. Built as a personal project to explore how a
trading strategy decomposes into independent, testable layers — screening, technical
analysis, fundamentals, news sentiment, risk management, and execution.

> ## ⚠️ Disclaimer — Research Use Only
>
> **This project is for research and educational purposes only. It is not investment
> advice, and it is not a recommendation to buy or sell any security.**
>
> - Nothing in this repository constitutes financial, investment, legal, or tax advice.
> - No performance claims are made. Past behaviour of any strategy does not indicate
>   future results.
> - The execution layer can place **real orders** against a live brokerage account.
>   Anyone running this code does so entirely at their own risk, and is solely
>   responsible for any resulting financial loss.
> - The author accepts no liability for any use of this code.
>
> If you run this at all, run it against a **paper-trading account** first.

---

## 1. Design

The system is deliberately split into independent layers so that each signal source can
be reasoned about, tuned, and disabled on its own. `trade_bot.py` is the only component
that combines them into a decision.

```
                        ┌──────────────────┐
                        │   trade_bot.py   │  orchestration:
                        │  (main control)  │  screen → signal → entry/exit → sizing
                        └────────┬─────────┘
                                 │
      ┌────────────┬─────────────┼─────────────┬────────────────┐
      │            │             │             │                │
┌─────▼─────┐┌─────▼──────┐┌─────▼─────┐┌──────▼──────┐  ┌──────▼──────┐
│  bot_ta   ││bot_fundam. ││ bot_news  ││  bot_risk   │  │   trader    │
│ technical ││fundamental ││ sentiment ││ risk limits │  │ Alpaca API  │
│ analysis  ││  scoring   ││           ││ & stops     │  │  execution  │
└───────────┘└────────────┘└───────────┘└─────────────┘  └─────────────┘
```

| Module | Lines | Responsibility |
|---|---:|---|
| `美股/trade_bot.py` | 1,474 | Orchestration: watchlist screening, signal aggregation, entry/exit cycles, position layering |
| `美股/bot_ta.py` | 1,081 | Technical analysis — trend, moving averages, momentum, candlestick context |
| `美股/bot_risk.py` | 461 | Risk layer — position sizing, stop placement (ATR / swing-low / MA), portfolio heat, exposure and sector caps, daily loss limit |
| `美股/bot_fundamental.py` | 294 | Fundamental screening and scoring |
| `美股/trader.py` | 229 | Alpaca REST wrapper — orders, account state, positions |
| `美股/bot_news.py` | 156 | News sentiment signal |
| `台股/tw_stock_advisor.py` | 597 | Taiwan-market screening and advisory logic |
| `台股/build_tw_universe.py` | 123 | Builds the Taiwan ticker universe |

### Notes on the risk layer

Signal generation is the easy part; most of the design effort went into the constraints
around it. `bot_risk.py` enforces stop-loss placement from several independent methods
(absolute %, ATR multiple, swing low, moving-average break), caps concurrent positions,
per-sector concentration, total exposure and aggregate portfolio heat, applies a daily
loss limit, and blacks out new entries around earnings dates.

---

## 2. AI-assisted research workflow

The repository also contains custom agent tooling used to run the qualitative research
layer alongside the rule-based bot:

- **`.claude/skills/trend-kline-analysis/SKILL.md`** — a reference methodology for trend
  and candlestick reading, written as a checklist rather than a pattern-memorisation
  table, used to sanity-check the technical layer's logic.
- **`.claude/commands/daily-brief.md`** — a custom slash command that compiles a daily
  research briefing from bot state: current positions, pending candidates, upcoming
  earnings within the blackout window, and gaps where a held position has no written
  thesis. It is explicitly scoped to **research and summarisation only** — it never
  places orders and never edits bot configuration.

The separation is intentional: the bot executes rules deterministically, while the agent
layer is confined to reading state and producing analysis for a human to act on.

---

## 3. Setup

### Requirements

- Python 3.10+
- An Alpaca account (use **paper trading**)

```bash
pip install requests yfinance
```

Technical indicators are implemented from scratch using only the standard library —
no pandas or numpy dependency. `yfinance` is used only for fundamentals and the
Taiwan-market data layer.

### Credentials

Credentials are read from environment variables and are never stored in the repository.

```bash
export ALPACA_API_KEY="your-key"
export ALPACA_API_SECRET="your-secret"
# some scripts use Alpaca's alternate variable names:
export APCA_API_KEY_ID="your-key"
export APCA_API_SECRET_KEY="your-secret"
```

### Configuration

Copy the example config and edit it:

```bash
cp bot_config.example.json 美股/bot_config.json
```

`bot_config.example.json` contains the full parameter set (71 keys) with a placeholder
watchlist. Key groups:

| Group | Examples |
|---|---|
| Watchlist & scanning | `watchlist`, `scan_interval_seconds`, `watchlist_max_size` |
| Trend / momentum | `stock_trend_ma_short`, `stock_trend_ma_long`, `stock_momentum_min_pct` |
| Risk limits | `max_risk_per_trade_pct`, `max_position_pct`, `max_portfolio_heat_pct`, `max_total_exposure_pct`, `daily_loss_limit_pct` |
| Stops | `absolute_stop_loss_pct`, `atr_stop_multiplier`, `swing_low_buffer_pct`, `ma_stop_consecutive_days` |
| Entry gating | `signal_diversity_required`, `cooldown_hours`, `earnings_blackout_days`, `min_holding_hours` |
| Position management | `position_layers`, `enable_partial_profit`, `partial_profit_r_multiple` |

Runtime state (`bot_state.json`) and logs are generated locally and are excluded from
version control — they contain account-specific holdings and trade history.

### Running

```bash
python 美股/trade_bot.py run --auto-screen        # paper / dry run
python 美股/trade_bot.py watchlist                # inspect watchlist
```

Read the disclaimer above before using any live-trading flag.

---

## 4. Status

Personal research project, developed and iterated on over time. The US-equity pipeline
is the more developed of the two; the Taiwan-market side covers screening and advisory
output without an execution layer.
