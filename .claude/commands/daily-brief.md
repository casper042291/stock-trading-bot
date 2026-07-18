---
description: 每日研究戰情室 — 讀機器人狀態，彙整持倉/候選/財報/大盤，產出當日 research/daily 檔案
---

你是這個量化交易專案的研究助手。機器人（trade_bot.py）負責規則化執行，你負責質化研究層。
現在執行「每日戰情室」流程。**只做研究與彙整，絕不下單、絕不改機器人設定檔。**

## 步驟

1. 讀取機器人狀態（用絕對路徑，檔案在專案根目錄）：
   - `bot_config.json` → `watchlist`、`last_screen_date`
   - `bot_state.json` → `layer_state`（持倉/已出場+出場原因）、`signals`（待進場候選）、
     `positions`、`market_state`、`trade_log` 最後幾筆
   - **鮮度判斷（重要）**：用 `bot_state.json` 的 `updated_at` 距今天數判斷機器人是否近期在跑，
     **不要**拿日誌檔的內容當「是否在運行」的依據。updated_at 距今 >1 天就明確警示「狀態過期，
     底下數字是舊快照」，並提醒機器人需手動 `python trade_bot.py run --live --auto-screen` 啟動。
   - 現行日誌是 `bot_run.log`（程式碼 log_line 寫入）；若存在可看尾端抓重點。
     ⚠️ **不要讀 `bot_output.log`——那是已棄用的舊 stdout 殘檔（可能停在數週前），會誤導判斷。**

2. 掃 `research/theses/` 有哪些持倉論述檔；比對目前 `layer_state` 裡 status=entered 的持倉，
   標出「有持倉但還沒建論述檔」的缺口。

3. 用 catalyst-calendar 的方法，對目前持倉 + signals 候選，列出**未來 7 天內**的財報/重大事件。
   特別標出落在機器人 earnings_blackout（財報前後 3 天禁新倉）的名字。

4. 產出當日戰情室，寫到 `research/daily/YYYY-MM-DD.md`（用今天日期），格式：

   ```
   # YYYY-MM-DD 每日戰情室

   ## 大盤 (market_state)
   - is_bullish / can_trade / 20MA vs 60MA 一句話

   ## 持倉盤點 (layer_state status=entered)
   | Ticker | 進場價 | 停損 | 論述檔? | 7天內財報? | 一句話狀態 |

   ## 待進場候選 (signals)
   | Ticker | 訊號 | 是否值得補研究(DCF/thesis) |

   ## 已出場複盤 (layer_state status=exit_signal / exited)
   - 機器人為什麼出場（exit_reasons）+ 一句話：這次規則對了嗎

   ## 本週催化劑 (未來7天)
   | 日期 | Ticker | 事件 | 撞到 blackout? |

   ## 今日研究待辦
   - [ ] 缺論述檔的持倉：...（建議跑 thesis-tracker）
   - [ ] 值得算估值的候選：...（建議跑 dcf-model）
   - [ ] 快到財報的持倉：...（建議跑 earnings-preview）
   ```

5. 最後在對話裡用 3-5 行摘要今天最該注意的事，並列出建議接下來手動觸發哪些 skill
   （例如「PLTR 已被規則停損，建議複盤論述」）。不要自動去執行那些 skill，讓使用者決定。

## 原則
- 全程唯讀機器人的檔案，只寫入 `research/` 底下。
- 找不到某個檔案就跳過該段並註明，不要編造數字。
- 日期一律絕對格式。
