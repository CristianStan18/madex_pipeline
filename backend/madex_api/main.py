"""MADEX HTTP API.

Nothing here can place, change or close a trade, and nothing writes to the
EA's log folder. Trading data is read-only. The endpoints that write do so
only to the backend's own database:

    POST /ingest                      copy new log rows into the database
    POST /reviews                     run the post-session review and store it
    POST /hypotheses/{id}/decision    record a human's approve or reject
    POST /experiments                 replay a rule over the feature export and store the result
    POST /hypotheses/{id}/experiment  the same, for an approved hypothesis
    POST /experiments/{id}/holdout    the single look at the held-back data
    POST /hypotheses/{id}/research    agent B drafts rules for an approved hypothesis; each is tested
    POST /ideas                       translate an idea in words into the rule language (a draft)
    POST /ideas/{id}/confirm|reject   the person's decision on the translation
    POST /ideas/{id}/test             test a confirmed idea; POST /signals tests a rule directly
    POST /ideas/{id}/research         agent B tests other readings of a tested idea; GET /idea-runs

Run from the backend folder:

    uvicorn madex_api.main:app --port 8000

Interactive documentation is then at http://127.0.0.1:8000/docs

The server has no login. Keep it bound to 127.0.0.1 (uvicorn's default) and
reach it from another machine through an SSH tunnel or a VPN.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import List, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi import Path as Path_
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import ValidationError

from . import (config, db, experiments, idea_research, ideas, ingest, llm, metrics, report, research,
               review, rulefile, rules, market_calendar)
from . import schemas as S

# live, tester, and one pair per forward-tested rule: fwd-<tag>, tester-fwd-<tag>
SOURCE = r"^(live|tester|fwd-[A-Za-z0-9-]+|tester-fwd-[A-Za-z0-9-]+)$"
DAY = r"^\d{4}-\d{2}-\d{2}$"


def _ingest_once() -> list[dict]:
    conn = db.connect(config.db_path())
    try:
        return ingest.ingest_dir(conn, config.log_dir())
    finally:
        conn.close()


async def _ingest_loop(every: int) -> None:
    while True:
        await asyncio.sleep(every)
        with contextlib.suppress(Exception):       # a bad pass must not kill the loop
            await asyncio.to_thread(_ingest_once)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    db.init(config.db_path())
    with contextlib.suppress(Exception):
        _ingest_once()
    task = None
    if config.ingest_every() > 0:
        task = asyncio.create_task(_ingest_loop(config.ingest_every()))
    yield
    if task:
        task.cancel()


app = FastAPI(
    title="MADEX API",
    version="0.2.0",
    summary="MADEX live and tester trading logs, and the post-session review agent.",
    lifespan=lifespan)


def get_conn():
    conn = db.connect(config.db_path())
    try:
        yield conn
    finally:
        conn.close()


class Scope:
    """The filter every data endpoint shares."""

    def __init__(self,
                 symbol: str = Query("US30"),
                 source: str = Query("live", pattern=SOURCE),
                 start: Optional[str] = Query(None, pattern=DAY, description="First day, YYYY-MM-DD"),
                 end: Optional[str] = Query(None, pattern=DAY, description="Last day, YYYY-MM-DD")):
        self.args = (source, symbol, start, end)


@app.get("/", include_in_schema=False)
def root():
    """The API has no page of its own; send a browser to the documentation."""
    return RedirectResponse("/docs")


@app.get("/health", response_model=S.Health, tags=["system"])
def health(conn=Depends(get_conn)):
    count = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    return dict(status="ok", database=str(config.db_path()), log_dir=str(config.log_dir()),
                log_dir_exists=config.log_dir().exists(),
                decisions=count("decisions"), trades=count("trades"),
                heartbeats=count("heartbeat"),
                last_ingest=conn.execute("SELECT MAX(ingested_at) FROM ingest_state").fetchone()[0])


@app.post("/ingest", response_model=List[S.IngestReport], tags=["system"])
def ingest_now():
    """Copy any new rows from the EA's log files into the database."""
    return _ingest_once()


@app.get("/sources", response_model=List[S.SourceInfo], tags=["data"])
def sources(conn=Depends(get_conn)):
    """Which symbols and runs the database holds, and the dates they cover."""
    return metrics.sources(conn)


@app.get("/summary", response_model=S.Summary, tags=["data"])
def summary(scope: Scope = Depends(), conn=Depends(get_conn)):
    return metrics.summary(conn, *scope.args)


@app.get("/equity", response_model=List[S.EquityPoint], tags=["data"])
def equity(scope: Scope = Depends(), conn=Depends(get_conn)):
    return metrics.equity(conn, *scope.args)


@app.get("/daily", response_model=List[S.DayRow], tags=["data"])
def daily(scope: Scope = Depends(), conn=Depends(get_conn)):
    return metrics.daily(conn, *scope.args)


@app.get("/calendar", tags=["data"])
def calendar(start: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
             end: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """US market holidays and early closes, US bank holidays (stocks open) and
    UK bank holidays between two dates."""
    return market_calendar.between(start, end)


@app.get("/hourly", response_model=List[S.HourRow], tags=["data"])
def hourly(scope: Scope = Depends(), skip_us_holidays: bool = Query(False), conn=Depends(get_conn)):
    """By hour of entry; skip_us_holidays leaves out US market holidays and early closes."""
    return metrics.hourly(conn, *scope.args, skip_us_holidays=skip_us_holidays)


@app.get("/decisions", response_model=S.Decisions, tags=["data"])
def decisions(scope: Scope = Depends(), conn=Depends(get_conn)):
    return metrics.decisions(conn, *scope.args)


@app.get("/execution", response_model=S.Execution, tags=["data"])
def execution(scope: Scope = Depends(), conn=Depends(get_conn)):
    return metrics.execution(conn, *scope.args)


@app.get("/uptime", response_model=S.Uptime, tags=["data"])
def uptime(scope: Scope = Depends(), conn=Depends(get_conn),
           session_minutes: int = Query(240, ge=1, le=1440)):
    return metrics.uptime(conn, *scope.args, session_minutes=session_minutes)


@app.get("/trades", response_model=List[S.TradeRow], tags=["data"])
def trades(scope: Scope = Depends(), conn=Depends(get_conn),
           limit: int = Query(500, ge=1, le=5000), offset: int = Query(0, ge=0)):
    return metrics.trades(conn, *scope.args, limit=limit, offset=offset)


@app.get("/compare", response_model=S.Compare, tags=["data"])
def compare(symbol: str = Query("US30"), a: str = Query("live", pattern=SOURCE),
            b: Optional[str] = Query(None, pattern=SOURCE), conn=Depends(get_conn)):
    """Run a against run b. By default the live run against the Strategy Tester
    run of the same EA; b defaults to a's tester counterpart."""
    return metrics.compare(conn, symbol, a, b or ingest.tester_of(a))


@app.get("/forward/{source}", tags=["research"])
def forward(source: str = Path_(..., pattern=SOURCE), conn=Depends(get_conn)):
    """What the backtest expected of a forward-tested rule: the experiment
    behind a run named fwd-E<id>, with its development and holdout results."""
    return rulefile.expectation(conn, source)


@app.get("/rulefiles/baseline", response_class=PlainTextResponse, tags=["research"])
def baseline_rulefile(max_trades_day: int = Query(15, ge=0, le=500)):
    """The live EA's own rule as a rule file, for the parity check: run
    MADEX_RuleEA with it beside MADEX_BaselineEA; the trades should match."""
    name, text = rulefile.for_baseline(max_trades_day)
    return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/experiments/{exp_id}/rulefile", response_class=PlainTextResponse, tags=["research"])
def experiment_rulefile(exp_id: int, max_trades_day: Optional[int] = Query(None, ge=0, le=500),
                        conn=Depends(get_conn)):
    """A research signal as a rule file for MADEX_RuleEA (save it in
    Common\\Files\\MADEX_Rules). max_trades_day overrides the experiment's cap; 0 = none."""
    try:
        name, text = rulefile.for_experiment(conn, exp_id, max_trades_day)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/report", response_class=PlainTextResponse, tags=["data"])
def markdown_report(scope: Scope = Depends(), conn=Depends(get_conn),
                    session_minutes: int = Query(240, ge=1, le=1440),
                    trade_rows: int = Query(200, ge=0, le=5000)):
    """Everything the dashboard shows for this filter, as one Markdown document."""
    source, symbol, start, end = scope.args
    return report.build(conn, symbol, source, start, end,
                        session_minutes=session_minutes, trade_rows=trade_rows)


# ---------------------------------------------------------------- review agent
@app.get("/llm", response_model=S.LLMStatus, tags=["review"])
def llm_status():
    """Which language model the review agent is set up to use. Never returns the key."""
    return llm.status()


@app.get("/facts", response_model=S.Facts, tags=["review"])
def facts(symbol: str = Query("US30"),
          day: Optional[str] = Query(None, pattern=DAY, description="Default: latest live day"),
          session_minutes: int = Query(240, ge=1, le=1440), conn=Depends(get_conn)):
    """The figures and rule-based flags for one live day. No model involved."""
    day = day or review.latest_live_day(conn, symbol)
    if day is None:
        raise HTTPException(404, f"there is no live data for {symbol}")
    f = review.build_facts(conn, symbol, day, session_minutes)
    return dict(symbol=symbol, day=day, facts=f, flags=review.build_flags(f))


@app.post("/reviews", response_model=S.Review, tags=["review"])
def run_review(symbol: str = Query("US30"),
               day: Optional[str] = Query(None, pattern=DAY, description="Default: latest live day"),
               session_minutes: int = Query(240, ge=1, le=1440),
               use_model: bool = Query(True, description="False stores facts and flags only"),
               conn=Depends(get_conn)):
    """Run the post-session review for one day and store it.

    A failed model call still returns a stored review, with status 'failed',
    the error, and the facts and flags, which do not depend on the model.
    """
    with contextlib.suppress(Exception):
        ingest.ingest_dir(conn, config.log_dir())
    try:
        return review.run_review(conn, symbol, day, session_minutes, use_model)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/reviews", response_model=List[S.ReviewListItem], tags=["review"])
def reviews(symbol: str = Query("US30"), limit: int = Query(50, ge=1, le=500),
            conn=Depends(get_conn)):
    return review.list_reviews(conn, symbol, limit)


@app.get("/reviews/{review_id}", response_model=S.Review, tags=["review"])
def get_review(review_id: int, conn=Depends(get_conn)):
    r = review.get_review(conn, review_id)
    if r is None:
        raise HTTPException(404, "no such review")
    return r


@app.get("/hypotheses", response_model=List[S.Hypothesis], tags=["review"])
def hypotheses(symbol: str = Query("US30"),
               status: Optional[Literal["proposed", "approved", "rejected"]] = Query(None),
               conn=Depends(get_conn)):
    return review.list_hypotheses(conn, symbol, status)


@app.post("/hypotheses/{hyp_id}/decision", response_model=S.Hypothesis, tags=["review"])
def decide(hyp_id: int, body: S.Decision, conn=Depends(get_conn)):
    """Record the human decision on a hypothesis. This changes nothing about trading."""
    if body.decision not in ("approved", "rejected", "proposed"):
        raise HTTPException(422, "decision must be approved, rejected or proposed")
    h = review.decide(conn, hyp_id, body.decision, body.note)
    if h is None:
        raise HTTPException(404, "no such hypothesis")
    return h


# ----------------------------------------------------------------- experiments
@app.get("/experiments/dataset", response_model=S.DatasetInfo, tags=["experiments"])
def dataset(symbol: str = Query("US30")):
    """Which feature export experiments run on, the features a filter may use,
    and the fixed rules results are judged by."""
    path = config.features_file(symbol)
    info = experiments.load_dataset(path)["info"] if path else None
    return dict(available=path is not None, folder=str(config.features_dir()), info=info,
                fields=experiments.FIELDS,
                protocol=dict(dev_share=experiments.DEV_SHARE, folds=experiments.FOLDS,
                              min_trades=experiments.MIN_TRADES, min_t=experiments.MIN_T,
                              min_folds=experiments.MIN_FOLDS))


def _run_experiment(conn, symbol, spec, hypothesis_id=None):
    try:
        return experiments.run(conn, symbol, spec, hypothesis_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/experiments", response_model=S.Experiment, tags=["experiments"])
def run_experiment(spec: experiments.RuleSpec, symbol: str = Query("US30"), conn=Depends(get_conn)):
    """Replay a rule (the baseline signal plus filters) and judge it by the fixed protocol."""
    return _run_experiment(conn, symbol, spec)


@app.post("/hypotheses/{hyp_id}/experiment", response_model=S.Experiment, tags=["experiments"])
def test_hypothesis(hyp_id: int, conn=Depends(get_conn)):
    """Turn an approved hypothesis into a rule and test it. Unapproved ones are refused."""
    row = conn.execute("SELECT symbol FROM hypotheses WHERE id = ?", (hyp_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "no such hypothesis")
    h = next(x for x in review.list_hypotheses(conn, row["symbol"]) if x["id"] == hyp_id)
    if h["status"] != "approved":
        raise HTTPException(409, "only approved hypotheses are tested")
    return _run_experiment(conn, h["symbol"], experiments.spec_from_hypothesis(h), hyp_id)


@app.get("/experiments", response_model=List[S.ExperimentListItem], tags=["experiments"])
def list_experiments(symbol: str = Query("US30"), limit: int = Query(200, ge=1, le=2000),
                     kind: Optional[Literal["filter", "signal"]] = Query(None,
                         description="filter = optimisation, signal = research; omit for both"),
                     conn=Depends(get_conn)):
    return experiments.listing(conn, symbol, limit, kind)


@app.get("/experiments/{exp_id}", response_model=S.Experiment, tags=["experiments"])
def get_experiment(exp_id: int, conn=Depends(get_conn)):
    x = experiments.get(conn, exp_id)
    if x is None:
        raise HTTPException(404, "no such experiment")
    return x


@app.post("/experiments/{exp_id}/holdout", response_model=S.Experiment, tags=["experiments"])
def holdout(exp_id: int, conn=Depends(get_conn)):
    """Run the rule once on the held-back data. Refused unless it passed on
    development data, and refused for a rule whose holdout was already used."""
    try:
        return experiments.run_holdout(conn, exp_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


# -------------------------------------------------------------- research agent
@app.post("/hypotheses/{hyp_id}/research", response_model=S.ResearchRun, tags=["experiments"])
def research_hypothesis(hyp_id: int, conn=Depends(get_conn)):
    """Agent B drafts up to three rules for an approved hypothesis, within its
    budget, and each is tested by the experiment runner. It never sees the holdout."""
    try:
        return research.run(conn, hyp_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get("/research", response_model=List[S.ResearchRun], tags=["experiments"])
def research_runs(symbol: str = Query("US30"), hypothesis_id: Optional[int] = Query(None),
                  conn=Depends(get_conn)):
    return research.listing(conn, symbol, hypothesis_id)


# -------------------------------------------------------------------- research
@app.get("/rules/vocabulary", tags=["research"])
def vocabulary():
    """The rule language: its grammar and every series it knows."""
    return dict(grammar=ideas._grammar(), series=rules.vocabulary())


@app.post("/rules/check", tags=["research"])
def check(body: S.RulesIn):
    """Parse rules and explain them in words, without running anything."""
    return experiments.check_rules(body.long, body.short)


@app.post("/ideas", response_model=S.Idea, tags=["research"])
def new_idea(body: S.IdeaIn, symbol: str = Query("US30"), conn=Depends(get_conn)):
    """Translate an idea in words into the rule language. The result is a draft:
    nothing is tested until a person confirms it."""
    try:
        return ideas.translate(conn, symbol, body.text)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/ideas", response_model=List[S.Idea], tags=["research"])
def list_ideas(symbol: str = Query("US30"), conn=Depends(get_conn)):
    return ideas.listing(conn, symbol)


@app.get("/ideas/{idea_id}", response_model=S.Idea, tags=["research"])
def get_idea(idea_id: int, conn=Depends(get_conn)):
    x = ideas.get(conn, idea_id)
    if x is None:
        raise HTTPException(404, "no such idea")
    return x


@app.post("/ideas/{idea_id}/confirm", response_model=S.Idea, tags=["research"])
def confirm_idea(idea_id: int, body: S.IdeaConfirm, conn=Depends(get_conn)):
    try:
        return ideas.confirm(conn, idea_id, body.long, body.short, body.exit, body.edit)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except (ValueError, ValidationError) as e:
        raise HTTPException(422, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))


@app.post("/ideas/{idea_id}/reject", response_model=S.Idea, tags=["research"])
def reject_idea(idea_id: int, conn=Depends(get_conn)):
    try:
        return ideas.reject(conn, idea_id)
    except LookupError as e:
        raise HTTPException(404, str(e))


@app.post("/ideas/{idea_id}/test", response_model=S.Experiment, tags=["research"])
def test_idea(idea_id: int, conn=Depends(get_conn)):
    try:
        return ideas.test(conn, idea_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/ideas/{idea_id}/research", response_model=S.IdeaRun, tags=["research"])
def research_idea(idea_id: int, conn=Depends(get_conn)):
    """Agent B proposes up to three other readings of a confirmed, tested idea,
    within the idea's budget; code rejects any that read an indicator the idea
    does not use, and each of the rest is tested. It never sees the holdout."""
    try:
        return idea_research.run(conn, idea_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get("/idea-runs", response_model=List[S.IdeaRun], tags=["research"])
def idea_runs(symbol: str = Query("US30"), idea_id: Optional[int] = Query(None), conn=Depends(get_conn)):
    return idea_research.listing(conn, symbol, idea_id)


@app.post("/signals", response_model=S.Experiment, tags=["research"])
def run_signal(spec: experiments.SignalSpec, symbol: str = Query("US30"), conn=Depends(get_conn)):
    """Test a rule written directly in the rule language."""
    try:
        return experiments.run_signal(conn, symbol, spec)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
