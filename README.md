# Nano gas desk — run it 24/7 on GitHub (free)

GitHub Actions runs the desk on GitHub's computers, so it keeps working with your
laptop closed:

- **every 30 minutes** (`.github/workflows/desk.yml`): weather, EIA storage, fund
  positioning, our own storage forecast, news, the daily call, the NG ICC scan, a
  paper robot for every market, and the war room page;
- **every 2 hours** (inside the same run): the market brains give a call for every
  other futures market (31) and forex pair (18) in the scan. The war room's **Markets
  board** shows a paper trade idea when a call and a fresh ICC setup agree. To refresh
  everything at once: Actions → gas desk → Run workflow, tick "refresh_all";
- **every night at 04:23 Lagos time** (`.github/workflows/scan.yml`): ICC across ~550
  markets, each checked on data it never saw and against a coin-flip luck baseline.

Results are saved back into the repo (`gas-desk/`), and the war room is published as a
web page (`docs/index.html`) you can open on your phone.

## Set it up (about 10 minutes, once)

1. **Make the repo.** On github.com: **New repository**, name it `nano-gas-desk`.
   - **Public** = unlimited free minutes and a free web page. Anyone with the link can
     see your paper trades and `gas-desk/config.json` (account size, risk limits).
   - **Private** = 2,000 free minutes a month and no free web page. Change the schedule
     in `.github/workflows/desk.yml` from `*/30 * * * *` to `7 * * * *` (hourly).
   Don't add a README or .gitignore on GitHub: this folder already has them.

2. **Push this folder.** In Terminal, inside the `nano-gas-desk` folder:
   ```
   git init -b main
   git add .
   git commit -m "nano gas desk"
   git remote add origin https://github.com/YOUR-USERNAME/nano-gas-desk.git
   git push -u origin main
   ```

3. **Let the worker save its results.** Repo → **Settings → Actions → General →
   Workflow permissions** → **Read and write permissions** → Save.

4. **Start it.** Repo → **Actions** tab (click "I understand… enable" if asked) →
   **gas desk** → **Run workflow**. Then do the same for **market scan**. After that
   they run on their own schedule.

5. **The war room on your phone** (public repo). Repo → **Settings → Pages** → Source:
   **Deploy from a branch** → Branch **main**, folder **/docs** → Save. In a minute or two it's
   live at `https://YOUR-USERNAME.github.io/nano-gas-desk/` and refreshes itself.

6. **Optional: official EIA data.** Get a free key at https://www.eia.gov/opendata/
   (email only), then repo → **Settings → Secrets and variables → Actions → New
   repository secret**: name `EIA_API_KEY`, value your key. Without it the storage
   forecast reads EIA's public history table instead.

## Good to know

- Once the worker runs on GitHub, use the web page. If you also want the Terminal
  war room on your Mac, run `git pull` first and don't commit `gas-desk/` from the Mac,
  or the two will fight over the same files.
- GitHub can start scheduled runs a few minutes late when it's busy. The paper robot
  catches up on every candle it missed, so nothing is lost.
- Free data sites sometimes throttle GitHub's servers. A desk that fails shows a ⚠ line
  under **Desk status** and simply tries again next run.
- GitHub pauses schedules in public repos after 60 days with no activity. The worker
  commits every run, which counts as activity. If it ever pauses, re-enable it in the
  **Actions** tab.

Paper trading only. Nothing here places an order. Not financial advice.

## If GitHub's own timer doesn't start the runs

GitHub sometimes doesn't fire scheduled workflows on a new repo. A free outside timer can press
"Run workflow" instead (cron-job.org, every 30 minutes):

- URL: `https://api.github.com/repos/<you>/nano-gas-desk/actions/workflows/desk.yml/dispatches`
- Method: POST, body `{"ref":"main"}`
- Headers: `Authorization: Bearer <fine-grained token with Actions: read and write on this repo only>`,
  `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
- A good call answers `204 No Content`. These runs refresh only what's due, like GitHub's own timer.

## Trading on MT5 (Order Executor + Risk Manager)

`mt5/ICC_Desk_Alerts.mq5` is an MT5 add-on (Expert Advisor). It reads each market's call from `docs/calls.csv`, watches
the 5-minute charts on your broker's prices with the desk's ICC rules, and when a setup agrees with the call:

- **Order Executor:** places the trade with its SL, TP and the lot size for `RiskMoney`. Real and funded accounts allowed
  (`AllowRealAccount`). Never trades against the desk's call or in the EIA report windows.
- **Risk Manager:** refuses a trade if it would break a limit: `MaxDailyLoss` (counting what open trades lose if every
  stop is hit), `MaxOpenTrades`, `MaxTradesPerDay`, `MaxSameCurrency` (open trades betting the same way on one currency),
  `MaxSpreadPct`, or one trade per market at a time. It closes any trade still open after `MaxHoldHours`.
- **Prop-firm guard** (set for a FundedNext $6,000 Stellar 2-Step: `PropStartBalance` 6000, `PropMaxLossPct` 10,
  `PropDailyLossPct` 5): before every trade it works out the equity if every open stop (manual trades too) and the new one
  were hit, and refuses unless that stays `PropBuffer` above the firm's limit (the higher of the static max-loss floor and
  today's start balance minus the daily limit). If equity still gets within half the buffer, it closes its own trades and
  stops until the next server day. It also opens nothing from `NewsBlockBefore` minutes before to `NewsBlockAfter` after
  high-impact news on the pair's currencies (MT5's economic calendar), and closes its trades Friday evening.
- Your phone gets a message for every trade opened, refused (with the reason and the levels) or closed (TP/SL and today's total).

Setup:

1. MT5: File > Open Data Folder > MQL5 > Experts: put `ICC_Desk_Alerts.mq5` there. Open it in MetaEditor (F4) and press Compile.
2. Tools > Options > Expert Advisors: tick "Allow WebRequest for listed URL", add `https://raw.githubusercontent.com`.
3. Tools > Options > Notifications: tick "Enable Push Notifications", enter the MetaQuotes ID from the MT5 phone app
   (Settings > Messages), press Test.
4. Turn on the Algo Trading button in MT5's top bar. Drag ICC_Desk_Alerts from the Navigator onto any chart, tick
   "Allow Algo Trading", set the inputs, press OK. MT5 must stay open.
