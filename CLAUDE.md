# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Day Trader is a pack of 13 Claude Code skills (`trader-*` folders) for day trading US (NYSE/NASDAQ) and Indian (NSE/BSE, "BharatTrader AI") equities/F&O. Each skill is a standalone stdlib-only Python CLI plus a `SKILL.md` that documents it for Claude. Skills chain together through JSON files written into a git-ignored `trader/` working directory:

```
scanner -> news -> entry -> exit -> timemachine -> budget -> risk -> broker   (one trade)
alerts: stop, target, flat by the close                                      (while open)
news / analyst / pelosi                                                      (standalone research, any time)
```

No trade is ever placed without the user typing an explicit "yes" to `trader-broker`, and `trader-risk` must `PASS` that exact order first. Indian-market trading is paper-only, long-only, at the schema level -- this is non-negotiable, not a default.

`dist/claude-chat/` is a built, standalone distribution bundle (zip + exploded copy) for Claude.ai (non-Code) chat. It's generated output -- don't hand-edit it; change the source `trader-*`/`guides` files and regenerate if asked.

## Commands

Run the full test suite (hermetic, offline, no network or API keys required):
```bash
python3 -m pytest tests/ -v
# or
python3 -m unittest discover -s tests -v
```

Run a single test file / test:
```bash
python3 -m pytest tests/test_risk.py -v
python3 -m pytest tests/test_risk.py::TestClassName::test_method_name -v
```

Config CLI (central config loader, shared by every skill):
```bash
python3 config/loader.py show --market IN
python3 config/loader.py validate --config trader/config.json
python3 config/loader.py init --market IN --out trader/config.json
```

Paper-trading stack (see "Paper-trading stack and research" below):
```bash
python3 scripts/daily_start.py status          # which watchers / the AI trader are running
python3 scripts/ai_trader.py show              # the AI paper account (both pools)
python3 scripts/ai_trader.py trigger --reason "..."   # one AI decision now
```

Each skill is invoked directly as a script, e.g.:
```bash
python3 trader-scanner/scan.py orb --market IN --at 10:15
python3 trader-risk/check.py --orders trader/orders.json --config trader/config.json --market IN
```
See `README.md` for the full command reference (both US and IN examples) and `trader-*/SKILL.md` for each skill's exact flags and contract.

No build step, no package manager, no dependencies to install -- Python 3.8+ standard library only (verified at runtime on 3.13).

## Architecture

**Hyphenated package names -- the one thing that trips up normal imports.** Skill folders (`trader-risk`, `trader-budget`, etc.) are valid directories but not valid Python package names, so nothing imports them as `import trader_risk`. Instead:
- Scripts add sibling skill folders to `sys.path` at the top of the file (see the `BASE_DIR` / `sys.path.insert` block at the top of `trader-options/options.py` or any other entrypoint) and then do a plain `import data_in`, `import entry`, etc.
- Tests do the same via a shared helper, `tests/_load.py`: `load("trader-risk", "check")` dynamically imports `trader-risk/check.py` as a module. Every test file starts with calls like `check = load("trader-risk", "check")`.
- `pyrightconfig.json` lists every skill folder in `extraPaths` so the type checker resolves these same cross-folder imports.

**Deterministic engine vs. AI orchestration.** The Python code is the sole source of truth for math, indicators, position sizing, statutory costs, and risk gating -- it is deterministic and unit-tested. Claude (the skill layer / `SKILL.md` prose) handles dialogue, research synthesis, and explanation, and must never invent a number the Python didn't produce or override a `BLOCK`/fail-closed result. Keep this boundary when adding features: new financial logic goes in the Python tool, not in a `SKILL.md`.

**Config resolution precedence** (`config/loader.py` → `config/schema.py`): runtime call overrides → `--config` file or `trader/config.json` → market template (`config/config.in.json` / `config/config.us.json`) → built-in `IN_DEFAULTS`/`US_DEFAULTS` in `config/schema.py`. Every loaded config gets a `_provenance` block (source, market, SHA-256 config hash, timestamp) -- changing any risk parameter changes this hash and invalidates prior order fingerprints. Hard-locked rules enforced in `schema.py` validation (not just convention): `paper: true` for `market: "IN"`, `min_reward_risk` floored at 1.0 (default 2.0; the floor was 2.0 until 2026-11-28, lowered by user decision for the AI book's quick-profit trading pool -- same floor in `order_fingerprint.py` x3 and `size.py`).

**Provider-agnostic market data** (`trader-alerts/data_in.py`): all skills consume a `MarketDataProvider` interface (`get_quote`, `get_historical_data`, `get_intraday_data`, `get_option_chain`, `get_market_status`, ...) rather than binding to one vendor's schema. Providers: `yahoo` (default, no auth, `DELAYED` 15m), `upstox` (optional, read-only, needs `UPSTOX_ANALYTICS_TOKEN`), `offline`/`simulated` (fixtures/tests). Every payload is tagged with a `data_status`/`tier` (`CURRENT`, `DELAYED`, `HISTORICAL`, `FIXTURE`, `SIMULATED`, `UNAVAILABLE`) -- never fabricate or silently upgrade a tier. Add a new provider by subclassing `MarketDataProvider` and calling `data_in.register_provider(name, cls)`; existing skills pick it up through `INDIA_MARKET_DATA_PROVIDER` without changes.

**Order safety chain**: `trader-budget/size.py` sizes and writes `trader/orders.json` → `trader-risk/check.py` validates against every limit in config and computes a truncated SHA-256 `order_fingerprint` (not HMAC) over normalized order params + policy snapshot, writing `trader/risk.json` with `PASS`/`BLOCK` → `trader-broker/ticket.py` re-verifies the fingerprint matches, requires an explicit human-reply string (e.g. `"yes buy 26 RELIANCE"`), then records the fill in `trader/portfolio.json`. Any change to stop/target/qty/policy changes the fingerprint and invalidates a prior approval -- never try to "patch around" a fingerprint mismatch.

**Signal provenance threading**: fields like `data_tier`, `is_historical_analysis`, `is_live_signal`, `provider`, `signal_freshness` are set once in `trader-entry` and threaded unchanged through `trader-exit` → `trader-budget` → `trader-risk` → `trader-broker`, which prints explicit warnings (e.g. `WARNING: HISTORICAL SIGNAL`) rather than silently treating stale/offline data as live. Preserve this threading when touching any of these modules -- don't recompute provenance downstream.

**`--now` clock override**: most CLIs accept `--now "YYYY-MM-DD HH:MM"` (market-local time) for deterministic backtests/tests. Any run using it is marked `clock_override: true, is_live_signal: false` even on a live-capable provider -- this is a safety property, not a test-only convenience, so don't bypass it when wiring new code paths.

**Two independent options code paths -- don't conflate them.** (1) `trader-entry/entry.py`'s `options_orb` setup is narrow (BUY CE only) and feeds the main `scanner -> entry -> exit -> budget -> risk -> broker` execution pipeline, but execution sizing is disabled there regardless (`trader-budget/size.py: SizeError`), so it never reaches a placeable order. (2) `trader-options/` (`options.py`'s `OptionsIntelligenceSpecialist`, `orchestrator.py`, `replay.py`) is a separate, larger, standalone decision-support engine -- it analytically evaluates BUY_CE, BUY_PE, SELL_CE, SELL_PE, and two debit spreads, with its own Greeks/premium modeling, statutory charges, and 4-tier sizing. It **never** writes `trader/orders.json` and never calls `trader-budget/size.py`'s sizing path or `trader-risk/check.py`'s order validator (it reuses `check.py` only as a library for its own portfolio-risk re-check) -- its output is terminal, for a human to read. Naked SELL_CE/SELL_PE there are fully evaluated and disclosed but unconditionally blocked by path (2)'s own `NAKED_OPTION_PROHIBITED` check (independent of `trader-risk/check.py`'s rule, which path 2 never calls). `trader-options/SKILL.md` is the authoritative, kept-in-sync spec for path (2)'s actual per-strategy status -- prefer it over `guides/OPTIONS_RISK_SPEC.md`, which mostly documents path (1).

**Current hard operational boundaries** (see `guides/FEATURE_STATUS.md` §1 for the full authoritative list -- check it before assuming a capability exists):
- Long-only execution everywhere; short-side signals (`vwap_rejection`) are analytical only, blocked fail-closed downstream.
- Options execution (both paths): never happens. Path 1 (`options_orb`) is BUY-CE-analytical-only. Path 2 (`trader-options/`) is decision-support-only by design, regardless of strategy.
- Options config gates in `trader-options`: `buy_ce_enabled`/`buy_pe_enabled` (default `true`) and `sell_ce_enabled`/`sell_pe_enabled` (default `false` -- gate the Bear Call / Bull Put credit spreads, opt-in since their margin is a heuristic estimate) each suppress that strategy's generation; `max_option_lots` is a hard sizing cap; `max_correlated_exposure_pct` caps capital committed to the broad-index correlation group (all 5 major indices) per sweep. Iron Condor remains unimplemented (needs a 4-leg combined-margin model and a range-bound trigger condition neither exists today).
- `trader-timemachine` historical replay covers `orb` (`history_replay`) and the four intraday setups the scanner trades -- `breakout_intraday`, `vwap_reclaim`, `ema_alignment`, `rsi_momentum` -- via `setup_history_replay`, which re-runs `trader-entry`'s own `evaluate()` on past sessions with a horizon matched to the plan. Other setups get the Monte Carlo only.
- Upstox integration is strictly read-only (GET only) -- never add an order-routing call against it.

## Paper-trading stack and research (`scripts/`, `trader-mcp/`) -- built 2026-11-17 to 2026-11-19

Everything here is **paper only** and never routes an order. These scripts reuse the skills' engines
(`trader-entry` evaluate, `trader-exit`, `size_trade`, `trader-risk/check.py`, the options specialist);
they add orchestration, not financial logic. State lives in git-ignored `trader/state/`.

**Daily operation.** `scripts/daily_start.py install` put a launchd agent
(`~/Library/LaunchAgents/com.daytrader.dailystart.plist`) that runs `daily_start.py start` at 09:00
Mon-Fri and at login; on an NSE trading day (`calendar_in`) it starts whatever isn't running, each under
`caffeinate -i`, logging to `trader/state/<name>.log`:
- `market_watch.py --equities` -- intraday watcher (exits at the 15:00 cutoff, so it's started daily);
- `ai_trader.py run`, `momentum_basket.py run` -- long-running daemons (`options_watch`/`equity_calls` retired 2026-12-01).
`daily_start.py status` shows what's up; `daily_start.py stop` stops them. Processes are found by script path
on the full command line: Homebrew python runs as `.../Python.app/Contents/MacOS/Python` and `caffeinate -i`
keeps a helper child naming the script, so a `pgrep python...` match hits the helper, not the worker (this
left duplicate watchers running until 2026-11-20). `start` stops duplicates, keeping the newest.
A sleeping Mac misses the open: `sudo pmset repeat wakeorpoweron MTWRF 08:55:00`.

**COUNCIL REVIEW 2026-12-01 -- what runs now (user approved P0+P1+P2; supersedes the quick-profit notes below).**
A 4-agent review (researcher / options trader / AI trader / developer) found no intraday or option-buy edge:
NIFTY and 94% of NIFTY200 drift DOWN open->close on average (equity returns are overnight); the watcher's setups
beat random picks but gross ~Rs 55/trade < Rs 73 charges; a book-faithful 1y replay of the quick-profit plan lost
Rs 9.5k/521 trades; no time/gap/NIFTY/1-per-day filter survived a holdout; option buys can't fit a Rs 2,000 stop;
weekly debit spreads/buys lose on bhavcopy prices. Changes:
- `book.py` `TRADING_EQUITY_ENABLED = TRADING_OPTIONS_ENABLED = False` (TRADING_POOL_PAUSED) and
  `INVESTING_AI_ENABLED = False` (INVESTING_RULES_ONLY: MCP previews are source="ai"). The AI records ideas with
  `shadow_trade` (live + 1 tick, p_win, rationale; walked by `mark()` with the real exit rules, scored at a Rs 2,000-
  risk size after charges); `shadow_stats` = net R, hit rate, Brier vs base rate. Re-enable only on evidence
  (>= 100 shadow trades with net R > 0 AND Brier < base, or a date-split replay that passes).
- `ai_trader.py`: new prompt (no Rs/day target, no quota, default NO TRADE, its own stats injected); alerts before
  09:50 batched into one run; near-gate / spread-call / multi-day-scan wakes removed; management wake at +/-0.5R
  or NIFTY crossing its open; reviews 09:50/11:00/13:30/15:50; max 10 runs/day; `mark()` on its own 60-s thread.
  `book.py` load->save is guarded by an flock on `ai_book.json.lock` (MCP server vs mark thread).
- Engine fixes (`book.py`): the fill's own 5m bar isn't walked; intraday walk stops at the 15:15 bar and flat-by
  exits at its close (even when marked late / next day); positional stops also walk today's 5m bars
  (gap-through = min(stop, open) - tick, flagged `gap_through`); option buys fill at the live ASK with drift and
  per-trade-loss checks; NIFTY filter re-checked at fill.
- `scoreboard.py`: the watcher's daily-loss halt uses the TRADEABLE book (first 3 calls/day); all-calls kept as
  `all_calls_*`. `timemachine.simulate_exit(fills="live")` matches the book's fills; `backtest_intraday.run_variant`
  defaults to it (results are more negative than earlier reports).
- `phone_alerts.py` `SEND_LEADS = False` (watcher alerts lose on average); shadow and basket events are labelled.
- INVESTING pool = `scripts/momentum_basket.py` (daily_start job; state `trader/state/momentum_basket.json`):
  top 10 of the 100 most-traded NIFTY200 names by 12-1 momentum, buffer 20, monthly rebalance, ~Rs 10k/name,
  stop -15%, target +35%, max hold 260 sessions, placed at 09:30 via the book (source="rule"), at most 3/day.
  `capital.ENFORCE_POOLS = {"investing": True}`. Benchmarks: NIFTYBEES and a seeded random-10 basket. Backtest:
  ~12%/yr, ~-30% drawdowns, +1-4 pts/yr over random baskets (noise-level; universe has survivorship bias).
- Retired from daily_start: `options_watch` and `equity_calls` (research scripts remain). `option_snaps` keeps
  recording chains; an intraday option-buy test needs >= 120 sessions of them.

**AI trader -- the primary path now** (`trader-mcp/`, `scripts/ai_trader.py`, `.mcp.json` -> `day-trader`).
The user's goal: an MCP server where the AI, not fixed rules, analyses and decides, triggered automatically.
- `trader-mcp/server.py`: stdlib-only MCP (JSON-RPC over stdio). 12 tools: market_status, get_quote,
  get_bars, get_signals, get_news, portfolio, journal, preview_equity_trade, preview_option_trades,
  place_trade, close_position, mark_positions.
- `trader-mcp/book.py` (state `trader/state/ai_book.json`): preview = `size_trade` + `build_order` inside the
  pool's free capital, then `trader-risk/check.py` must PASS (preview_id valid 10 min). place = rationale
  required, paper fill at live price + 1 tick, refused if > 0.25R past the preview (chasing) or if the fill's
  loss to the stop exceeds the per-trade limit, and the order is re-checked by trader-risk (fingerprint must
  match). Option buys: only SIGNAL VALIDATED + actionable BUY_CE/BUY_PE from the specialist; sells/spreads
  are never placeable. Exits are rules run by `mark()` without the AI: stop (checked before target within a
  bar), target, 15:20 flat-by (intraday), 60-session time stop (positional). The journal pairs every
  rationale with its outcome -- that's how the AI is judged.
- Capital cap NOT ENFORCED while testing (user, 2026-11-20): `scripts/capital.py` `ENFORCE = False`. Every
  tool still reports committed capital, but nothing is refused or shrunk for it; trades are sized as if
  the pool were empty. Per-trade/daily loss, trades/day, net R:R and trader-risk BLOCKs are unchanged.
  Flip `ENFORCE = True` to restore the caps below.
- Two SEPARATE pools of Rs 1,00,000 each (config `budget`): `trading` = intraday equity + option buys,
  `investing` = multi-day equity. Each pool keeps its own broker-style order records, so trader-risk's
  daily loss (Rs 5,000 at stops of today's entries), 3 entries/day and duplicate rules apply per pool.
- `scripts/ai_trader.py run`: marks the book every 2 min in session and runs `claude -p` (only the
  `mcp__day-trader` tools allowed) on new intraday alerts (at once, even inside the 10-min gap), setups
  refused just under the gate (net R:R >= 1.8; hourly at most, never into runs kept for the reviews still
  ahead), a new spread call, a new multi-day scan, and reviews at 09:35/11:00/13:30/15:50; max 16 runs/day.
  2026-11-20..26 the prompt told the AI to TAKE every watcher alert that passed trader-risk; result: 36
  alerts lost Rs 9,689 net, so since 2026-11-26 alerts are LEADS again -- the AI takes one only if it can
  name what makes it better than the average alert.
  trader-risk's consecutive-loss cooling-off counts TODAY's closed trades only (it used to never reset:
  it blocked every entry, so no win could ever clear it -- the pool was locked all of 2026-11-26).
  `trigger --reason "..."` is the hook for any external API/webhook; `show` prints the account.
- QUICK-PROFIT trading pool (user decision 2026-11-28, after a friend's paper bot booked Rs 4-5k/day on
  Rs 1L): `book.py` `TRADING_MIN_RR = 1.0` -- trading-pool equity and option buys need net R:R >= 1.0 after
  charges (passed to the options worker as `--min-rr`); the investing pool and the rule watchers keep 2.0.
  The prompt tells the AI to re-plan leads to realistic intraday targets, book profit early with
  close_position, check NIFTY/BANKNIFTY option buys, and aim for 1-3 trades a day. Per-trade/daily loss,
  trades/day, long-only, paper-only unchanged. Not backtested: the 1y intraday research says fixed setups
  have no edge at 2.2R either; judge it by the journal.
- NIFTY-up rule (2026-11-28, `book.py` `NIFTY_UP_REQUIRED`): trading-pool stock longs need the last completed
  NIFTY 5m close above the session open and the 5m EMA20, else `NIFTY_FILTER` refusal (fails closed without
  bars). 6-month replay (scratch harness over bt_cache signals_1y, May 28..Nov 26 2026, swing stop, 1.2R,
  1.0 gate, 3/day): unfiltered -Rs 40.9k, NIFTY-up -Rs 2.7k (+Rs 17k before Rs 19.7k charges); a 1.0R target
  never passes the 1.0 net gate; a minimum position risk (Rs 800-1,500) made it WORSE (-16.7k..-32k).
- `option_snapshots.py run` (daily_start job, 0.5 req/s): nearest-expiry NIFTY/BANKNIFTY chains every 5 min,
  +/-20 strikes, to `trader/state/option_snaps/YYYY-MM-DD.jsonl` -- our own intraday option history so
  option buys can be replayed later (no historical intraday option data otherwise).
- Phone alerts (2026-11-28, `scripts/phone_alerts.py`, called from `ai_trader.py run` every poll and after each
  AI run): iMessage from the Mac's Messages app to the user's own number (config `trader/state/notify.json`,
  git-ignored). Sends AI OPEN/CLOSE journal events, watcher equity alerts only while NIFTY is up (fails closed),
  and a 15:35 summary; one batched message per check; a failed send is retried. Verified from both a terminal
  and a launchd job (macOS Automation permission granted).
- NSE's official MCP servers (read-only, no key) are in `.mcp.json` and allowed for the AI: `nse-live`
  (live quotes/indices/movers, 1-5 min refresh) and `nse-history` (bhavcopy daily OHLCV, breadth, VIX).
  No F&O / option chain / intraday bars -- Upstox stays the data source; these are context only.
- The AI can't override a BLOCK, change a limit, short, sell naked options, or move a stop after entry.
  Going live would need the user's explicit decision AND a broker with an order API (Upstox is read-only).

**Rule-based watchers (now leads for the AI, and benchmarks):**
- `market_watch.py`: every 5m candle, scans NIFTY200 (with `--equities`) + options indices; plan = trader-exit
  swing stop + 2.2R target, sized by `size_trade` (net R:R >= 2.0 after charges). Alerts ->
  `opportunities.csv`, refusals -> `rejected.csv`. Daily-loss halt latches in `daily_halt.json` only on
  PRICED losses; unpriced calls block the cycle (fail closed) without latching (a false halt on 2026-11-19
  09:36 came from counting unfilled calls as stop-outs). Trading-pool capital cap via `scripts/capital.py`.
- `scoreboard.py`: marks today's calls with realistic fills (`timemachine.simulate_exit`), writes
  `scoreboard_day.json` (net_inr, net_inr_worst_case) that the halt reads. `probability.py`: odds from
  backtest base rates (shown as context; no better than base rate on unseen days).
- `equity_calls.py`: multi-day ideas after the close (15:45) from `swing_signals.py`, 2.5R target, 60-session
  hold; labelled CALL only if the setup passed the 10y backtest -- none does, so all are RESEARCH. Its paper
  ledger (`equity_ledger.csv`) takes ideas while open risk <= Rs 5,000 and the investing pool has room.
- `options_watch.py` + `trader-options/positional.py`: NIFTY monthly Bear Call / BANKNIFTY trend credit
  spreads, plus (2026-11-26) a NIFTY weekly Bull Put (2 sessions before each weekly expiry, d0.20, 2 strikes
  wide; thinner edge) -- the variants that passed under both time bases, on a Black-Scholes-on-VIX MODEL;
  Rs 6,000/lot spread budget (user-approved, spreads only), at most 2 open and 1 per rule (user, 2026-11-26),
  trading-pool capital cap; ledger `options_ledger.csv` tracked at real chain prices.
- Speed (2026-11-20, cycles were ~290s and skipped every other candle; now ~50s): `market_watch.py` sets
  `UPSTOX_BATCH_WORKERS=4`, `UPSTOX_MAX_RPS=5` and `UPSTOX_HIST_CACHE_DIR` for itself and its children.
  `data_in.UpstoxMarketDataProvider` then fetches batches in parallel under a shared request-rate cap
  (one retry after a 429; Upstox's Cloudflare edge returns error 1015 on bursts) and caches
  historical-candle chunks that hold only past sessions for the day (today's bars always come live).
  All opt-in env vars; defaults unchanged. `scripts/upstox_speed.py` holds each process's share (watcher 5
  req/s, AI's MCP server 3, equity_calls 3, background board 2, options_watch 2); with a cap set, a single
  request also gets one retry after a 429 (the AI hit 429s at 15:48 on 2026-11-20 without it). The per-cycle scoreboard is `--calls-only` (daily-loss total,
  under 1s); the full board re-pricing rejected setups runs in the background every 15 min at 2 req/s.
- `capital.py`: per-pool committed capital for these ledgers (unreadable row = whole cap, fail closed). The
  AI book does its own accounting and never shares capital with them.

**Research findings (don't re-derive; re-run the harness before changing a default):**
- `backtest_intraday.py` (37 NIFTY200 sessions): fixed intraday setups are ~break-even before charges;
  charges cost 0.2-0.5R/trade. 1-year re-run 2026-11-27 (150 NIFTY200 symbols, 239 sessions, 47 variants incl.
  volume/RS/time-of-day/single-setup filters, report in bt_cache/report_1y.txt): NO variant is positive at portfolio
  level on both design and holdout; the live swing stop + 2.2R plan is -0.06R/-0.05R per trade. The 2.0 net R:R gate refuses most signals (tight stops on a Rs 75k position
  cap make Rs ~74 charges ~20% of risk) and the refused ones averaged -0.24R -- refusals aren't missed money.
- `backtest_swing.py` (10y daily): no chart formation / RS / scanner daily setup beats random entries after
  charges at 10-60 day holds.
- `backtest_spreads.py`: only monthly NIFTY bear calls / BANKNIFTY trend spreads pass, ~Rs 100-350/lot/month
  with ~Rs 5-6k worst month -- model-validated only. SUPERSEDED 2026-11-27 by real prices:
  `backtest_spreads_real.py` (NSE F&O bhavcopy closes, 1,916 sessions 2019-02..2026-11, real expiries) --
  all 3 live rules and the weekly bear call LOSE (avg -Rs 50..-640/lot/trade, 79-86% wins vs ~88% needed:
  a d0.20 2-strike spread collects ~Rs 12 on ~Rs 88 risk; the VIX-priced model overstated credits). A 648-variant
  grid (delta, width, days, side, 2x stop) found 2/324 distinct passers, both 4-strike (~Rs 13k/lot, over the
  Rs 6k budget), +Rs 30-75/trade, neighbours negative: multiple-testing noise, not an edge.
  Upstox expired-instrument data needs the Plus plan (UDAPI1149).
- Options gate fix (2026-11-19): `trader-options` gated buys on T1 = the underlying's 1R target, which can
  never reach 2.0 net R:R, so every BUY_CE/BUY_PE was rejected. Default is now `target_rr_gate="T2"`.
- `--now` replays judge instrument-cache freshness on the replayed date (trader-exit plan, trader-broker
  fill/derivative validation), not today.

## Guides

`guides/` holds the detailed specs behind the README's summary -- consult before changing behavior they describe:
- `MASTER_PRODUCT_SPEC.md` -- architecture overview, market rules table, the 22-item standardized analysis report format.
- `FEATURE_STATUS.md` -- per-skill audit: exact I/O contracts, test coverage, and non-negotiable limitations (source of truth for "is X supported").
- `STRATEGY_SPEC.md` -- the intraday strategies, entry/stop/target rules, and the opportunity scoring formula.
- `CONFIGURATION_SPEC.md` -- full config schema field reference and precedence.
- `OPTIONS_RISK_SPEC.md` -- options state machine and per-strategy support status.
- `DATA_SOURCE_MATRIX.md` -- provider capability matrix and data tier/freshness policy.

## Conventions when editing

- New or changed financial logic (sizing, stops, targets, statutory costs, risk checks) needs matching test fixtures/assertions under `tests/` -- this repo's examples in the README are reproduced exactly by the test suite, so numbers must stay consistent.
- Preserve fail-closed behavior: raise a typed error (`ConfigError`, `SizeError`, `PlanError`, `TicketError`, `AuthenticationConfigError`, etc.) rather than guessing a default when required data/config is missing.
- Never log, print, or persist credentials (`UPSTOX_ANALYTICS_TOKEN`, etc.); `order_fingerprint.py` strips credentials and volatile `_provenance` fields before hashing -- keep that true for any new field you add to order payloads.
- Keep syntax compatible with Python 3.8 (no walrus-heavy/3.9+-only constructs) even though CI runs on 3.13.
