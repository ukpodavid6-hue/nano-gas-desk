---
name: nano-gas-desk
description: A free, small-scale trading desk. It reads weather forecasts (ECMWF/GFS), EIA storage and CFTC fund positioning to set a daily natural gas bias, gives daily calls for 31 other futures and 18 forex pairs from public clues, finds ICC entries, replays 10,000 outcomes, sizes in micro contracts and paper trades every market. Use it for a gas brief, a market's call, ICC setups, or checking a trade.
---

# Nano gas desk

A one-person version of a hedge-fund weather desk for natural gas, built from free public data.
It doesn't try to beat the big funds. It trades on the same side as the moves they push, which
can last hours or days, and it times entries with the ICC method (Indication, Correction, Continuation).

**It never places orders.** Everything is paper trading. The user places any real order themselves, at
their own broker, and only after their paper results justify it. Don't offer to place trades.

## How it fits together

```
weather.py  ─┐
storage.py  ─┼─> brief.py ──> bias.json ("long" / "short" / "none")
cot.py      ─┘                    │
                                  v
            icc.py check ──> plan.json ──> icc.py replay ──> risk.py check ──> risk.py journal add
```

All scripts are standard-library Python 3.8+ (nothing to install). They live in `scripts/`. Results are
saved to `./gas-desk/` in the folder you run from, or to the folder in the `NANO_GAS_DESK` environment
variable. Run them as `python3 scripts/<name>.py ...` from this skill's folder, or by their full path.

## The war room (the main screen)

`python3 scripts/warroom.py --live` is the easiest way to run the whole desk. It refreshes everything
(the ICC scan every 5 minutes, weather and storage hourly, fund positioning every 6 hours), writes
`gas-desk/warroom.html` and opens it in the browser. The page reloads itself every minute. Its clocks
(local, New York, UTC), the market open/closed light and the EIA countdown tick live. Stop it with Ctrl+C.
`python3 scripts/warroom.py --refresh` refreshes once and opens it. `python3 scripts/warroom.py` just
redraws what is already saved. The page is one self-contained file and needs no internet to view.
It shows today's call, why, desk freshness, the 14-day demand chart (this run vs last run vs normal),
storage vs the 5-year average, fund crowding, the price with ICC levels, the trade ticket with its
replay odds and PASS/BLOCK, the paper record and the backtest.
The **Markets board** has one card per market (gas plus 49 brains), sorted with trade ideas and calls first, and filters for "With a call", "All" and each sector: its call, each clue with +/−, the ICC setup on the
side the call allows, and the paper robot's record. A green **TRADE IDEA · PAPER** box (entry, stop, target, and the dollar risk
on one micro contract) appears only when a fresh ICC continuation fired in the last 2 candles on the same side as the call,
outside a report window. A setup against the call or in a report window is shown greyed out, not as an idea.

## The workers (run the desk with nobody watching)

`python3 scripts/worker.py desk` runs whatever is due: weather hourly, storage hourly on Thursdays (otherwise every 6h),
fund positioning and the storage forecast every 12h, news hourly, the brief whenever data changed, and the ICC scan,
the paper robots (one per market) and the war room page every run, the market brains every 2h. It also writes the page to `docs/index.html`.
`python3 scripts/worker.py scan` runs the nightly market scan. `python3 scripts/worker.py all` does everything now.
GitHub Actions (`.github/workflows/desk.yml` every 30 min, `scan.yml` nightly) runs these for free 24/7.
README.md has the setup steps.

- **Paper robot** (`paper_bot.py run | show | reset`): walks every new NG 5m candle, enters at the open of the candle after an
  ICC continuation, and exits at the stop, the target or after 24 h. It keeps two ledgers: **filtered** (only trades the desk's
  call allowed at that moment, using `bias_history.json`, and none within 30 min of EIA) and **all** (every signal). The
  difference in average R between the two, once both have 30+ trades, shows whether the weather/storage/funds filter adds an edge.
  The first run only starts the clock, so the record is truly forward.
- **Market scan** (`scan.py run [--only futures|forex|stocks] [--symbols A,B]`): ICC on ~32 futures, ~18 currency pairs and the
  S&P 500 (from Wikipedia, with a built-in fallback list). Each market's 60 days are split into older ⅔ (discovery, needs ≥ +0.15R
  a trade over 10+ trades) and newest ⅓ (confirmation, ≥ +0.10R over 5+). The same signals are also traded in a random direction
  to show how many markets would pass by luck. `scan_history.json` shows which markets pass night after night. Present this
  honestly: if passes aren't well above the luck level, the list is mostly noise.
- **Storage forecast** (`storage_forecast.py run`): fits the last ~3 years of weekly EIA storage changes against that week's
  heating and cooling degree days, forecasts the next report with an error band, and scores itself once the real number is out.
  The storage desk then scores the report against it: less gas than forecast is a bullish surprise, more is bearish (±1 in the brief).
  Uses `EIA_API_KEY` if set, else EIA's public history table.
- **Market brains** (`brains.py run [--market GC] | show`): the same idea as the gas brief, for every other market the scan
  covers: 31 futures and 18 forex pairs. Each one scores a few free public clues (+1 / −1 each) and gives a daily call of
  LONG ONLY (score ≥ +2), SHORT ONLY (≤ −2) or STAND DOWN. Fewer than 2 clues loaded means STAND DOWN. Runs every 2 hours
  (every desk refreshes on a run started by hand). Calls go to `brains.json` and `bias_history_<CODE>.json`.

  | Sector | Markets | Clues |
  |---|---|---|
  | Energy | CL, BZ, HO, RB | EIA weekly stocks vs the 5-year pattern (crude, diesel or gasoline), trend, funds. No new trades 30 min either side of Wednesday's EIA report |
  | Metals | GC, SI, PL, PA, HG | real interest rates (FRED DFII10), the dollar index (copper: risk mood instead of rates), trend, funds |
  | Grains | ZC, ZS, ZW, KE, ZM, ZL | 14-day rain and heat vs normal in the growing regions in season (US Corn Belt, Brazil, Argentina, US Plains, Black Sea), trend, funds |
  | Softs | KC, SB, CC, CT | rain (and Brazil coffee frost in Jun–Aug) in the coffee, cane (Brazil, India), cocoa (Ivory Coast, Ghana) and West Texas cotton regions in season, trend, funds |
  | Livestock | LE, GF, HE | feed cost (corn, for GF and HE), trend, funds. LE has only 2 clues, so it rarely makes a call |
  | Indices | ES, NQ, YM, RTY | fear gauge (VIX), US 10-year yield, trend, funds (leveraged funds) |
  | Bonds | ZB, ZN, ZF, ZT | expected Fed path (2-year yield), inflation expectations (FRED T10YIE), flight to safety (VIX spikes), trend, funds |
  | Crypto | BTC | risk mood, the dollar, trend, funds |
  | Forex | 18 pairs | 2-year rate gap where free daily yields exist (USD FRED, EUR ECB, CAD Bank of Canada), risk mood (JPY/CHF safe havens vs AUD/NZD/CAD/MXN/ZAR/NGN), commodity links (CAD and NGN with oil, AUD with copper, ZAR with gold), trend, funds from both currencies' CFTC futures |

  Fund crowding works like the gas desk's: it only scores when the clues point against a crowded side (squeeze fuel), and
  otherwise adds a warning. These are simple, public rules, not secrets, and some markets have only 2–3 clues (GBP/USD,
  EUR/GBP, live cattle), so they rarely make a call. Each market has its own paper robot (`paper_bot.py run --market GC`, or
  `paper_bot.py all`), so the filtered-vs-all ledgers show over time whether a brain adds an edge. Forex risk is sized on a
  1,000-unit micro lot at today's rate.
- **MT5 add-on** (`mt5/ICC_Desk_Alerts.mq5`): an Expert Advisor with an Order Executor and a Risk Manager. It reads the
  desk's calls from `docs/calls.csv` (written on every run), checks the 5-minute charts of the watched markets on the broker's
  own prices with the same ICC rules (a line-for-line copy of `icc.run_icc`), and when a setup fires in the direction of the
  call it places the trade with SL, TP and the lot size for the chosen risk (MT5's own profit calculator, so yen pairs, gold and
  indices are sized right). Real accounts allowed via `AllowRealAccount`; never against the call or in the EIA report
  windows. The Risk Manager refuses trades over `MaxDailyLoss` (with every open stop counted), `MaxOpenTrades`,
  `MaxTradesPerDay`, `MaxSameCurrency` or `MaxSpreadPct`, allows one trade per market, and closes trades older than
  `MaxHoldHours`. A prop-firm guard (`PropStartBalance`, `PropMaxLossPct`, `PropDailyLossPct`, `PropBuffer`) refuses any trade whose worst case (every open stop plus the new one) would come within the buffer of the firm's daily or max loss limit, and closes its trades if equity gets close anyway; it also skips high-impact news (MT5 calendar) and closes before the weekend. Every trade opened, refused or closed is sent to the phone with times in Lagos and on the MT5 clock. It
  pauses with a warning if the desk's calls are more than 30 hours old. Needs MT5 open, Algo Trading on,
  `https://raw.githubusercontent.com` allowed under Tools > Options > Expert Advisors, and push notifications on.
- **Strategy backtest** (`history.py run | show`, or the "strategy backtest" workflow): brain-filtered ICC on every market over
  the last 30 days (5-minute candles), 90 and 365 days (1-hour candles; free 5-minute history stops at 60 days). Each past
  day's call is rebuilt from data known that day (prices to the day before, FRED with a 2-day lag, EIA 5 days after the week,
  CFTC 3 days after the report). Forecast weather can't be replayed, so gas uses trend + funds and grains/softs skip crop
  weather. Writes `history.json` with the strategy's stats and raw ICC's for comparison.
- **News** (`news.py run`): free headlines (Google News searches, EIA Today in Energy), tagged weather/storage/LNG/supply/policy.
  It's context, not a signal.

## The daily routine

1. **Brief** (once or twice a day, ideally after the ECMWF/GFS runs land; 00z and 12z are the big ones):
   `python3 scripts/brief.py --refresh`
   This runs the weather, storage and positioning desks, then writes today's bias.
2. **Look for a setup** (on the user's 5m or 15m chart):
   `python3 scripts/icc.py check` (add `--interval 15m` for 15-minute candles)
   If a continuation just fired, it saves `plan.json` and says whether it agrees with the bias.
3. **Check the odds:** `python3 scripts/icc.py replay`
4. **Check the risk:** `python3 scripts/risk.py check` (PASS or BLOCK, with the reasons)
5. **Record the paper trade:** `python3 scripts/risk.py journal add`. Later, close it with
   `python3 scripts/risk.py journal close <id> --exit <price>`. Use `journal stats` for the running score.

First time only: run `python3 scripts/weather.py normals` (it builds "normal" demand from 10 years of
past weather, so it takes a minute) and `python3 scripts/risk.py init`. Then have the user edit
`gas-desk/config.json` (account size, max loss per trade, contract).

## What each desk says, in plain words

- **Weather** (`weather.py`): heating plus cooling demand (degree days, base 65 F) across 20 big US cities,
  weighted by rough metro population, for the next 14 days. The signal comes mostly from the **change since
  the last forecast run**: more demand than last run is bullish, less is bearish. The vs-normal number is the
  backdrop. Thresholds: ±5 degree days vs last run, ±15 vs normal.
- **Storage** (`storage.py`): the EIA Thursday report (10:30 a.m. New York). Below the 5-year average is
  supportive, above is heavy. A gap that shrinks or grows by 10+ bcf in a week shows the turn.
- **Positioning** (`cot.py`): fund (managed money) net position, ranked 0-100 against 3 years. It isn't a
  signal on its own. It says how crowded a side is. Crowded short plus bullish data means squeeze fuel,
  and crowded long plus bearish data means selling fuel.
- **Brief** (`brief.py`): weather score (−3..+3) + storage (−2..+2) + a crowding nudge (±1). A total of
  +2 or more means only long setups, −2 or less means only shorts, anything else means no clear edge
  (sit out or paper only).

## ICC rules (same as the user's Pine Script)

Indication = a candle closes through a key swing (10 bars each side). Correction = price comes back to
the broken level (within 0.5 ATR), or a Fib of the move with `--correction fib382`/`fib50`.
Continuation = a candle closes through the latest small swing inside the pullback (3 bars each side).
Stop = the correction's extreme ± 0.2 ATR. Target = 2R. Options: `--swing`, `--minor`, `--rr`,
`--stop-buffer`, `--session 08:00-14:30` (New York time), `--eia-blackout 30`.

`icc.py backtest` runs the rules over the last 60 days (both sides, longs only, shorts only). Under 30
trades is too small to trust. Say so.

## Risk rules (risk.py check)

Blocks a trade when any of these is true: the stop or target is on the wrong side; the signal is more than
60 minutes old; reward:risk is below 1.5; even 1 contract risks more than `max_loss_usd`; the trade goes
against today's bias (or there's no fresh bias, or the bias is "none"); it's within 30 minutes of the EIA
report; the market is closed; today's paper losses hit `daily_loss_limit_usd`; or a paper trade is still
open.

Contracts: `MNG` micro = $1,000 per $1.00 move ($1 per 0.001), `QG` e-mini = $2,500, `NG` = $10,000.
For a CFD, set `"contract": "CFD"` and the broker's `point_value`. On 5-minute NG a stop is often
5-10 cents, so **one micro contract often risks $50-100**. If that is more than the user's max loss,
the honest answer is to skip the trade, use a wider timeframe with a smaller account share, or keep paper
trading. Don't raise the limit for them.

## How to present results

- Lead with the bias and the one or two reasons that drive it, then any warnings (EIA soon, stale data,
  market closed).
- When a plan exists: entry, stop, target, contracts and dollar risk, replay odds, PASS or BLOCK.
- Always say that the replay is a simulation and the backtest is history, not a promise.
- If the user is in Nigeria (or anywhere else), give times in their local time. The scripts already print
  the computer's local time next to New York time.

## When data won't load

The scripts need to reach api.open-meteo.com, archive-api.open-meteo.com, ir.eia.gov, www.eia.gov, news.google.com,
en.wikipedia.org (scan only),
www.cftc.gov and query1/query2.finance.yahoo.com (plus api.weather.gov for
`--source nws`). If a fetch fails with "could not reach", the environment is blocking the network.
Tell the user plainly. They can run the same commands on their own computer (Terminal: `python3 scripts/brief.py --refresh`),
or allow those sites in their network settings. Don't make up numbers to fill the gap.

## Data sources and licences

- Weather: Open-Meteo (CC BY 4.0, free for non-commercial use, up to 10,000 calls a day; weather data by
  Open-Meteo.com) serving ECMWF IFS and NOAA GFS. For use that earns money, check Open-Meteo's terms or use
  `weather.py run --source nws` (US National Weather Service, public domain, about 7 days).
- Storage: U.S. EIA Weekly Natural Gas Storage Report, ir.eia.gov/ngs/wngsr.json (public domain).
- Positioning: CFTC Commitments of Traders, disaggregated futures-only yearly files (cftc.gov), NYMEX natural gas code 023651.
- Prices: Yahoo Finance chart data for NG=F and the other markets (unofficial; it can lag or change, so check against the broker).
- Market brains: FRED (St. Louis Fed, public CSV: DFII10, DGS2, DGS10, T10YIE), ECB Data Portal (euro area 2-year AAA yield),
  Bank of Canada Valet API (2-year benchmark yield), EIA weekly stocks (WCESTUS1, WGTSTUS1, WDISTUS1), CFTC disaggregated and
  traders-in-financial-futures yearly files, Open-Meteo for crop regions.
- The replay method (rebuilding the rest of the session from the market's own same-time-of-day candles)
  is adapted from Jake Schincariol's day-trader-skill (MIT): github.com/Jakeschincariol/day-trader-skill.
- `assets/ICC_Concept_Strategy.pine` is the matching TradingView strategy. Set its long/short toggles
  from the brief.

## Testing without internet

`python3 tests/test_offline.py` runs every command on synthetic sample data in `tests/fixtures/`.
`tests/make_fixtures.py` rebuilds that data. The numbers in it are made up.

Not financial advice. The user can lose money. Most short-term traders do.
