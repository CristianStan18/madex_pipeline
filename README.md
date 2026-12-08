# MADEX Pipeline

Three layers with one rule between them: **the feature schema is the contract.**

```
  MQL5                        CSV                    Python
  ────────────────────        ─────────────────      ──────────────────────
  MADEX_FeatureExport    →    *_M1_features.csv  →   madex.schema  (load)
  (capture)                   THE CONTRACT           madex.strategy (decide)
                                                     madex.backtest (replay)
  MADEX_*_EA             ←    order intent       ←   madex.strategy
  (execution)
```

MQL5 permanently owns **capture** and **execution** — it is the only thing
with access to the tick stream, the level engine and the order book. Python
owns **research, backtest and decision logic**. Replacing MetaTrader later
means rewriting the two MQL5 ends; the middle is untouched.

## The contract

`mql5/MADEX_FeatureExport.mq5` writes one row per **closed M1 bar**, always —
not only when something happens. `python/madex/schema.py` defines the same
columns in the same order.

**If you change one, change the other in the same commit.** Everything here
depends on those two files agreeing, and nothing will warn you when they stop.

## Porting rule

A strategy is one function:

```
decide(bar, history, position) -> Decision{action, sl_pts, tp_pts, size}
```

Write the MQL5 EA's logic against exactly this signature, reading exactly the
contract fields. Then porting to Python is translating one function, not
rebuilding a system. Stops and targets are in **points** on both sides so the
numbers mean the same thing.

Keep state out of strategies. An accumulator that drifts between the two
implementations is the hardest kind of port bug to find.

## Running it

```bash
cd python
python3 -E -s make_sample.py ../data/sample_M1_features.csv   # synthetic data
python3 -E -s run_backtest.py ../data/sample_M1_features.csv
```

Replace the sample with a real export once the exporter has run.

## What the backtester assumes

Stated plainly, because every backtest lies and the only useful kind tells
you how:

- A decision on bar N fills at the **open of bar N+1**. No same-bar entry.
- Feed prices are **bid**. A buy pays the spread on entry.
- When stop and target both sit inside one bar's range, **the stop is assumed
  to hit first**. Pessimistic on purpose: the optimistic assumption
  manufactures edge out of ignorance about the intrabar path.
- `pessimistic=False` exists to **measure** that gap, never to report a
  result. A large gap means the bar-level backtest cannot settle the
  question and you need tick replay.
- Commission defaults to zero. **Set it.** On retail accounts it is often
  the difference between a strategy that works and one that does not.

## Baselines

`FlatStrategy` never trades — the true zero line. `LevelBreakStrategy` is the
November hypothesis, kept deliberately: it was shown to have no edge
out-of-sample on US30 and USDCHF (0 of 23 hourly cells held). A candidate
that cannot beat a known-dead strategy is not a candidate.

Always read `trades` before `expectancy`. The sample run shows a filtered
variant at +72 points per trade on **six trades** — that is noise wearing a
result's clothing, and it is in the output precisely so the habit of checking
n comes first.

Use `walk_forward()` before believing anything. A strategy profitable overall
but losing in half the folds is a lucky period, not a strategy.

## Known limits

- Tick-derived columns (path, efficiency, realized vol, spread stats) are
  only meaningful on real ticks. Run the exporter live or with
  "Every tick based on real ticks".
- The replay is bar-level. Intrabar sequencing is unavailable by
  construction; the pessimistic/optimistic gap is the diagnostic.
- Move shape transfers across data vendors; **cost does not**. Measured on
  US30: two sources agreed on median MFE (163 vs 154) and MAE (−210 vs −200)
  while spread distributions diverged sharply. Validate costs on the venue
  you will actually trade.

## Live run, backend and dashboard (added November)

```
  MetaTrader                         backend (FastAPI + SQLite)          clients
  ───────────────────────────        ─────────────────────────────       ───────────────
  MADEX_BaselineEA  ── CSV logs ──►  ingester ──► madex.db ──► API  ──►  dashboard
  (trades, logs)                     (copies new rows)      (read-only)  agents (next)
```

- `mql5/MADEX_BaselineEA.mq5` is the live baseline. It writes three files to
  `Common\Files\MADEX_Live\`: `<symbol>_decisions.csv` (every signal, taken or
  skipped), `<symbol>_trades.csv` (every closed trade) and
  `<symbol>_heartbeat.csv` (one row per minute while the EA is alive).
  Strategy Tester runs write `tester_<symbol>_*.csv` instead.

- `backend/` is the API. It copies the EA's CSV rows into SQLite and serves
  every figure the dashboard shows. Nothing in it can place or change a trade,
  and it never writes to the EA's log folder.

  ```
  cd backend
  pip install -r requirements.txt
  uvicorn madex_api.main:app --port 8000        # docs at http://127.0.0.1:8000/docs
  python -m pytest -q                           # tests (needs: pip install pytest httpx)
  ```

  Settings are environment variables: `MADEX_LOG_DIR` (folder with the EA's
  CSV files; defaults to MetaTrader's `Common\Files\MADEX_Live`), `MADEX_DB`
  (the SQLite file) and `MADEX_INGEST_EVERY` (seconds between automatic
  ingests, default 30).

  To review on a different machine from the one running MetaTrader, copy the
  CSV files to it and point `MADEX_LOG_DIR` at the copy. Ingesting is
  idempotent, so copying the whole files again each day is fine.

  The API has no login. Keep it on 127.0.0.1 and use an SSH tunnel or a VPN
  from other devices.

- The **review agent** (`backend/madex_api/review.py`) runs after a session.
  Code computes every figure and the operational flags; the model writes the
  wording and proposes at most three hypotheses; code then checks each
  hypothesis against the tester history and lists any number in the model's
  text that is not in the figures it was given; a person approves or rejects.
  Nothing a review says changes how the EA trades.

  The model is any server that speaks the OpenAI chat format. In PowerShell,
  before starting the API:

  ```
  $env:GROQ_API_KEY    = "..."                      # never put the key in a file
  $env:MADEX_LLM_MODEL = "<a model name>"           # python -m madex_api.llm lists them
  # for a local llama.cpp server instead:
  # $env:MADEX_LLM_BASE_URL = "http://127.0.0.1:8080/v1"
  ```

  Run it from the dashboard's Review tab, or from a scheduled task:
  `python -m madex_api.review` (add `--day 2026-11-16`, or `--no-model` for
  figures and flags only).

- The **experiment runner** (`backend/madex_api/experiments.py`, step 3, no
  model involved) replays a rule over the feature export: the live EA's signal
  plus up to four filters. The protocol is fixed in the code: the first 80% of
  trading days are development data in 4 folds; a filter must beat the rest of
  the baseline's trades with t >= 2 and in 3 of 4 folds; the last 20% is a
  holdout that a rule may use once, and only after passing. Every experiment
  is stored. Only approved hypotheses can be tested from the Review flow.
  Set `MADEX_FEATURES_DIR` to the folder with `<symbol>_M1_features_*.csv`
  (defaults to MetaTrader's `Common\Files\MADEX_Pipeline`).

- **Agent B** (`backend/madex_api/research.py`, step 4) takes one approved
  hypothesis and drafts up to three rules that test it; the experiment runner
  judges each. It sees the development results of earlier rules for that
  hypothesis, never the holdout, cannot change exits or the protocol, and has
  a budget of 6 experiments per hypothesis. Repeated rules are skipped. Run it
  with the Research button in the Optimisation tab.

- The dashboard has two experiment sections that share one test count:

  * **Optimisation**: filters on the live EA's signal ("which of its trades
    are better?"), judged against the rest of its trades.
  * **Research**: new entry signals written in the **rule language**
    (`backend/madex_api/rules.py`), judged on whether they make money on
    their own (t >= 2 across days, 3 of 4 folds, at least 200 trades), with
    the baseline shown alongside for reference. Example:

    ```
    short: cross_below(ema(10), ema(50), 3) and cross_below(ema(20), ema(50), 3) and ema(50) < ema(100)
    ```

    Rules are evaluated when each M1 bar closes, from that bar and earlier
    ones only (a test checks there is no look-ahead), with the same session,
    spread gate, one-position-at-a-time and fill model as everywhere else.
    The rule language reproduces the EA's own signal trade for trade.

  An idea typed in words goes through `backend/madex_api/ideas.py`: the model
  translates it and lists every reading it had to choose, or says what the
  language cannot express; code writes the rule back out in words; you
  confirm, edit or reject; only a confirmed idea is tested. Testing the same
  rules on the same data again returns the stored result instead of counting
  a second test.

- **Agent B on ideas** (`backend/madex_api/idea_research.py`) proposes other
  readings of an idea you confirmed and tested: the alternatives the
  translator listed, or numbers you left open. Code rejects any variant that
  reads an indicator the idea does not use or trades a side it does not
  trade; the exit stays the idea's. Budget: 6 experiments per idea, yours
  included; repeats are skipped for free. It sees development results only.
  Run it with "Agent B: other readings" on the idea's card.

- **Forward tests** (`mql5/MADEX_RuleEA.mq5`, step 5): one EA that trades any
  rule file. Download a research result's *Rule file* from the Research tab,
  save it in `Common\Files\MADEX_Rules`, attach the EA to an M1 chart of the
  symbol and enter the file name. Its logs go to the same folder as the
  baseline's, named `fwd-<tag>_<symbol>_*.csv` (tester: `tester_fwd-...`),
  and the dashboard shows each rule as its own run, with what the backtest
  expected of it.

  How the EA stays faithful to the backtest: `backend/madex_api/rulefile.py`
  compiles each rule into a short stack program, so MQL5 never parses the rule
  language, and the EA computes every series from bars exactly as
  `rules.py` does (not with MT5's own indicators, which differ). Tick series
  use the feature exporter's code, and level/structure series its engine,
  read at the same moment. Two checks back this up:

  ```
  python -m pytest -q                                    # includes the checks below on synthetic data
  python tools/engine_check/run.py --features <export.csv> ["long rule || short rule" ...]
  ```

  The second compiles the EA's engine section as C++ (needs g++) and replays
  a feature export through it: on the year of US30 data, 14 rules covering
  every series gave the same signal as Python on every bar, apart from 3 bars
  where two averages were exactly equal and the last floating-point bit
  decided.

  **Parity check before trusting a forward test:** run MADEX_RuleEA on
  `baseline.rule` (Research tab, "Forward testing and the parity check") in the
  Strategy Tester over the same dates and settings as MADEX_BaselineEA, then
  compare the two tester runs in *Live vs tester*. They should take the same
  trades. Rules that read `level_high`, `level_low` or `trend` can differ for
  a while at the start of a run, because the level engine's state depends on
  how much history primed it.

- `dashboard/app.py` is a Streamlit page that only calls the API:

  ```
  cd dashboard
  pip install -r requirements.txt
  streamlit run app.py
  ```

- `start_madex.bat` starts both on Windows.

- `python/research/screen.py` is the indicator screen: it trains on the early
  part of a feature export and reports, on the unseen part, whether any
  combination of inputs predicts trade outcomes after costs.

Known limit: the tester files append across Strategy Tester runs. Runs over
different dates, or repeat runs with the same settings, are fine. Delete the
`tester_*.csv` files before a run with different settings over dates already
in them, or the two runs will be mixed.
