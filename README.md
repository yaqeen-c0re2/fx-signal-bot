# FX Signal Bot — USD/ZAR + EUR/USD

Intraday day-trade signals (4H bias → 1H confirmation → 15m trigger, with 5m-vs-15m execution advice)
posted to your own Discord server. Free to run on GitHub Actions. **Tool/framework — not financial advice.**

## What it does
- Scores 7 confluence points per direction; posts BUY/SELL only at **4/7+** (otherwise WAIT).
- Safety vetoes on top (editable in `CONFIG["VETOES"]`): must align with 4H+1H trend, must be inside the
  pair's active session, no signal right before/after high-impact news.
- Entry, SL, TP1 (1:2), TP2 (1:2.5–1:3), estimated hold time, lot size and Rand risk, news summary, reasoning.
- Tells you to **execute on 5m or 15m**. 5m is only advised when the spread is small versus 5m movement,
  we're in the London/NY overlap, momentum is above normal and 5m agrees. USD/ZAR will almost always say 15m.
- Daily briefing (07:00 SAST) + "major news in 60 min" heads-up pings.

---
## PART 1 — Discord (new server + webhook) ~5 minutes

### Path A (easiest — no bot needed)
1. Discord → **+** (left sidebar) → *Create My Own* → *For me and my friends* → name it `FX Signals`.
2. Create a text channel called `forex-signals` (hover *Text Channels* → **+**).
3. Hover the channel → ⚙ **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook**.
4. Click the new webhook → **Copy Webhook URL**. Keep it private (anyone with it can post in your channel).

### Path B (bot creates the channel + webhook for you — optional)
1. https://discord.com/developers/applications → **New Application** → name it.
2. Left menu **Bot** → **Reset Token** → copy the token (secret).
3. Left menu **OAuth2 → URL Generator**: scope `bot`; permissions: *Manage Channels, Manage Webhooks,
   View Channels, Send Messages, Embed Links* (on your own private server you can simply tick *Administrator*).
4. Open the generated URL, pick your new server, **Authorize**.
5. Discord → User Settings → Advanced → turn on **Developer Mode**. Right-click your server icon → **Copy Server ID**.
6. On your PC: `pip install discord.py`, set `DISCORD_BOT_TOKEN` and `GUILD_ID`, run `python setup_discord.py`.
   It creates `#forex-signals` (if missing) and prints the **webhook URL**. The bot isn't needed after that.

---
## PART 2 — New GitHub repository

### Without git (simplest)
1. github.com → **+** → **New repository** → name `fx-signal-bot`.
   Choose **Public** (Actions minutes are unlimited for public repos; a private repo only gets ~2,000 min/month,
   which a 5-minute schedule will exceed). Nothing secret is in the code — the webhook lives in *Secrets*.
2. **Add file → Upload files** → drag in everything from this folder (keep the `.github/workflows/signals.yml` path;
   if the dot-folder won't drag in, use *Add file → Create new file* and type `.github/workflows/signals.yml`).
3. **Commit changes**.

### With git
```bash
cd fx-signal-bot
git init && git add . && git commit -m "FX signal bot"
git branch -M main
git remote add origin https://github.com/<you>/fx-signal-bot.git
git push -u origin main
```

### Add your secret + settings
- Repo → **Settings → Secrets and variables → Actions → New repository secret**
  Name `DISCORD_WEBHOOK_URL`, value = your webhook URL.
- Same page, **Variables** tab (optional): `ACCOUNT_BALANCE_ZAR` (e.g. `350`) and `CONTRACT_SIZE`
  (`100000` standard, `1000` for many cent accounts — check your broker).

### Switch it on
- Repo → **Actions** tab → enable workflows if asked → **FX signals** → **Run workflow** → mode **test**.
  A "✅ FX Signal Bot connected" message should appear in Discord.
- Then run mode **status** to see the current score/WAIT reasons for both pairs.
- From then on it runs by itself every 5 min, Mon–Fri 07:00–18:55 SAST.
  (GitHub pauses schedules on repos with no activity for 60 days — just re-enable or push a small change.
  Scheduled runs can also start a few minutes late; for 60-second polling run `python signal_bot.py --loop` on your PC.)

---
## Run on your own PC instead
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."   # Windows: set ...
python signal_bot.py --test
python signal_bot.py --loop        # fast polling (CONFIG["POLL_SECONDS"], default 60 s)
```

## News feed
- USD/EUR high-impact events come from a free calendar feed. If it's down, the signal says so.
- ZAR events (SARB MPC, SA CPI) are usually **not** in that feed — add them to `manual_news.json`:
  ```json
  [{"time_utc": "2026-12-17T08:00:00", "currency": "ZAR", "title": "SARB MPC rate decision"}]
  ```

## Important notes on USD/ZAR & small accounts
- **Spread:** USD/ZAR spreads are wide and widen further at rollover and around news. Defaults in `PAIRS`
  (EUR/USD 1 pip, USD/ZAR 40 pips) are guesses — set your broker's real numbers. Expect slippage on stops.
- **Rand risk:** USD/ZAR moves ~300–600 pips per 15m candle range, so a structural SL is often R30–R60 at 0.01 lots
  on a standard account. The bot flags this loudly when 0.01 lots exceeds your safe cap (5% = R17.50 on R350).
  A cent/micro-contract account (set `CONTRACT_SIZE`) is what makes R200–R500 workable.
- **Test on demo first**, then a cent account, for several weeks before real money. The scoring rules are
  rule-based and unbacktested; treat signals as a checklist assistant, not a guarantee.
- Data comes from Yahoo Finance (free, ~15 min of delay is possible on some FX symbols, and prices differ slightly from
  your broker's). For truly live prices swap `fetch()` for your broker/data API (OANDA, Twelve Data, etc.).
- Markets can gap, requote, or fail to fill. Never risk money you can't afford to lose.

---
## Backtest
- GitHub: **Actions → Backtest → Run workflow**. When it finishes, open the run: the summary is shown on the page and
  `backtest-results` (with `backtest_trades.csv`) is downloadable at the bottom.
- PC: `python backtest.py` (or `--pairs EURUSD`).
- It replays ~60 days of 15m data (Yahoo's limit) through the same scoring rules and reports signals per day, win rate,
  average R, profit factor, max drawdown, hold times, and how many signals would exceed your Rand risk cap.
- Pessimistic rules: spread charged on every trade, stop assumed first if SL and TP are in the same candle,
  everything closed at session end. Not covered: past news, 5m-vs-15m advice, slippage.
- Change the rules or spreads in `signal_bot.py`, re-run, and compare.

## Adding SARB / South African events (`manual_news.json`)
Each event needs `time_utc` (UTC, not SA time — subtract 2 hours from SAST), `currency`, and `title`:
```json
[
  {"time_utc": "2027-01-29T13:00:00", "currency": "ZAR", "title": "SARB MPC rate decision"},
  {"time_utc": "2027-01-21T08:00:00", "currency": "ZAR", "title": "SA CPI (Stats SA)"}
]
```
(Example dates only — copy the real ones from resbank.co.za and statssa.gov.za or a calendar filtered to South Africa.)
Edit on GitHub: open `manual_news.json` → pencil icon → edit → **Commit changes**. The next run uses it.

## Setting your real spreads
In `signal_bot.py` find `PAIRS` and change `spread_pips` for each pair.
- MT5: *Market Watch* → right-click → *Columns* → tick **Spread**. It's shown in points; on 5-digit quotes
  10 points = 1 pip (a USD/ZAR spread of 400 points = 40 pips).
- Or use your broker's *contract specifications* page (average/typical spread) and, better, note the live spread
  at several times: London/NY overlap, a quiet hour, 22:00 UTC rollover, and just before news.
- Use the typical spread during the 07:00–16:00 UTC session, then re-run the backtest.
