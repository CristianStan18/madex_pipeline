"""Response shapes. These are the API's contract and appear in /docs."""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel


class SourceInfo(BaseModel):
    source: str
    symbol: str
    first_day: Optional[str]
    last_day: Optional[str]
    trades: int
    decisions: int
    last_entry: Optional[str]


class Summary(BaseModel):
    trades: int
    days: int
    net_pts: float
    per_trade_pts: Optional[float]
    win_rate: Optional[float]
    profit_factor: Optional[float]
    max_drawdown_pts: Optional[float]
    account_result: float
    median_hold_secs: Optional[float]


class EquityPoint(BaseModel):
    exit_time: str
    pnl_pts: float
    equity: float


class DayRow(BaseModel):
    day: str
    trades: int
    net_pts: float
    win_rate: float
    holiday: Optional[str] = None          # e.g. "US market closed: Thanksgiving Day"


class HourRow(BaseModel):
    hour: int
    trades: int
    net_pts: float
    per_trade_pts: float
    win_rate: float


class ReasonCount(BaseModel):
    reason: str
    signals: int


class HourSignals(BaseModel):
    hour: int
    taken: int
    skipped: int


class Fault(BaseModel):
    time: str
    dir: int
    reason: str
    spread_pts: Optional[float]
    atr_pts: Optional[float]
    retcode: Optional[int]


class Decisions(BaseModel):
    signals_in_session: int
    taken: int
    taken_share: Optional[float]
    signals_outside_session: int
    by_reason: List[ReasonCount]
    by_hour: List[HourSignals]
    faults: List[Fault]


class ExitKind(BaseModel):
    exit_kind: Optional[str]
    trades: int
    average_pts: float
    worst_pts: float
    best_pts: float


class ExitMiss(BaseModel):
    entry_time: str
    dir: int
    exit_kind: Optional[str]
    sl_pts: Optional[float]
    tp_pts: Optional[float]
    pnl_pts: float
    exit_miss_pts: Optional[float]


class Execution(BaseModel):
    entry_slip_pts: Optional[float]
    stop_miss_pts: Optional[float]
    target_miss_pts: Optional[float]
    matched: int
    trades: int
    by_exit: List[ExitKind]
    spread_atr: List[float]
    largest_exit_misses: List[ExitMiss]


class UptimeDay(BaseModel):
    day: str
    running_pct: float
    able_pct: float


class Uptime(BaseModel):
    has_heartbeat: bool
    session_minutes: int
    running_pct: Optional[float]
    able_pct: Optional[float]
    days: List[UptimeDay]


class TradeRow(BaseModel):
    position_id: int
    entry_time: str
    exit_time: str
    dir: int
    entry_price: Optional[float]
    exit_price: Optional[float]
    exit_kind: Optional[str]
    pnl_pts: float
    profit: Optional[float]
    held_secs: Optional[int]
    lots: Optional[float]
    slip_pts: Optional[float]
    spread_atr: Optional[float]
    sl_pts: Optional[float]
    tp_pts: Optional[float]
    atr_pts: Optional[float]
    exit_miss_pts: Optional[float]


class MatchedTrade(BaseModel):
    minute: str
    dir: int
    entry_price_live: Optional[float]
    entry_price_tester: Optional[float]
    exit_kind_live: Optional[str]
    exit_kind_tester: Optional[str]
    pnl_pts_live: float
    pnl_pts_tester: float


class Compare(BaseModel):
    live: Summary
    tester_all: Summary
    tester_same_days: Optional[Summary]
    tester_last_day: Optional[str]
    matched: List[MatchedTrade]
    live_only: int
    tester_only: int


class IngestReport(BaseModel):
    file: str
    source: str
    symbol: str
    kind: str
    rows_read: int
    rows_added: int
    rows_bad: int


class Health(BaseModel):
    status: str
    database: str
    log_dir: str
    log_dir_exists: bool
    decisions: int
    trades: int
    heartbeats: int
    last_ingest: Optional[str]


# ------------------------------------------------------------ review agent
class LLMStatus(BaseModel):
    base_url: str
    model: Optional[str]
    key_set: bool
    ready: bool


class Flag(BaseModel):
    code: str
    severity: str
    text: str
    evidence: List[str]


class Facts(BaseModel):
    symbol: str
    day: str
    facts: dict
    flags: List[Flag]


class ConditionOut(BaseModel):
    field: str
    low: Optional[float]
    high: Optional[float]


class HistoryCheck(BaseModel):
    verdict: str                       # supported | not_supported | too_few | no_history
    note: Optional[str] = None
    trades_matching: Optional[int] = None
    trades_other: Optional[int] = None
    per_trade_matching: Optional[float] = None
    per_trade_other: Optional[float] = None
    difference: Optional[float] = None
    t: Optional[float] = None


class Hypothesis(BaseModel):
    id: int
    review_id: int
    symbol: str
    day: str
    title: str
    statement: str
    rationale: Optional[str]
    evidence: List[str]
    conditions: List[ConditionOut]
    expected: str
    refuted_if: Optional[str]
    history: Optional[HistoryCheck]
    status: str                        # proposed | approved | rejected
    decided_at: Optional[str]
    note: Optional[str]


class AnomalyOut(BaseModel):
    what: str
    severity: str
    evidence: List[str]


class Review(BaseModel):
    id: int
    symbol: str
    day: str
    created_at: str
    status: str                        # ok | failed
    model: Optional[str]
    base_url: Optional[str]
    error: Optional[str]
    duration_ms: Optional[int]
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    facts: dict
    flags: List[Flag]
    headline: Optional[str]
    operations: List[str]
    anomalies: List[AnomalyOut]
    ungrounded_numbers: List[str]
    hypotheses: List[Hypothesis]
    skipped_repeats: List[dict] = []        # model proposals dropped as repeats of earlier splits


class ReviewListItem(BaseModel):
    id: int
    day: str
    created_at: str
    status: str
    model: Optional[str]
    hypotheses: int
    headline: Optional[str]


class Decision(BaseModel):
    decision: str                      # approved | rejected | proposed (to undo)
    note: str = ""



# ------------------------------------------------------------- experiments
class Experiment(BaseModel):
    id: int
    created_at: str
    symbol: str
    name: str
    spec: dict
    spec_hash: str
    hypothesis_id: Optional[int]
    dataset: Optional[dict]
    n_on_dataset: Optional[int]
    verdict: Optional[str]     # insufficient | rejected | filter_helps | profitable_dev
    dev: Optional[dict]
    holdout: Optional[dict]
    holdout_at: Optional[str]
    error: Optional[str]
    proposer: str = "user"
    rationale: Optional[str] = None
    research_id: Optional[int] = None
    kind: str = "filter"
    idea_id: Optional[int] = None
    idea_run_id: Optional[int] = None


class ExperimentListItem(BaseModel):
    id: int
    created_at: str
    symbol: str
    name: str
    spec: dict
    spec_hash: str
    hypothesis_id: Optional[int]
    dataset: Optional[dict]
    n_on_dataset: Optional[int]
    verdict: Optional[str]
    holdout_at: Optional[str]
    error: Optional[str]
    proposer: str = "user"
    rationale: Optional[str] = None
    research_id: Optional[int] = None
    kind: str = "filter"
    idea_id: Optional[int] = None
    idea_run_id: Optional[int] = None
    trades: Optional[int]
    per_trade_pts: Optional[float]
    split_difference: Optional[float]
    split_t: Optional[float]
    holdout_held: Optional[bool]


class DatasetInfo(BaseModel):
    available: bool
    folder: str
    info: Optional[dict] = None
    fields: dict
    protocol: dict



# ---------------------------------------------------------- research agent
class Budget(BaseModel):
    used: int
    limit: int
    left: int


class ProposalOutcome(BaseModel):
    name: str
    rationale: str = ""
    status: str                    # tested | skipped
    reason: Optional[str] = None
    experiment_id: Optional[int] = None
    verdict: Optional[str] = None
    long: Optional[str] = None     # research variants: the rule that ran
    short: Optional[str] = None


class ResearchRun(BaseModel):
    id: int
    hypothesis_id: int
    symbol: str
    created_at: str
    status: str                    # ok | failed
    model: Optional[str]
    error: Optional[str]
    duration_ms: Optional[int]
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    proposals: List[ProposalOutcome]
    note: str
    budget: Budget



class IdeaRun(BaseModel):
    id: int
    idea_id: int
    symbol: str
    created_at: str
    status: str                    # ok | failed
    model: Optional[str]
    error: Optional[str]
    duration_ms: Optional[int]
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    proposals: List[ProposalOutcome]
    note: str
    budget: Budget

# ------------------------------------------------------------------ research
class IdeaTest(BaseModel):
    id: int
    verdict: Optional[str]
    created_at: str


class Idea(BaseModel):
    id: int
    symbol: str
    created_at: str
    text: str
    status: str                    # draft | not_expressible | failed | confirmed | rejected
    long_rule: Optional[str]
    short_rule: Optional[str]
    long_words: Optional[str]      # the rule in words, written by code
    short_words: Optional[str]
    exit: Optional[dict]
    assumptions: List[str]
    missing: List[str]
    model: Optional[str]
    error: Optional[str]
    edited: bool
    decided_at: Optional[str]
    experiments: List[IdeaTest]


class IdeaIn(BaseModel):
    text: str


class IdeaConfirm(BaseModel):
    edit: bool = False             # true: use the rules below instead of the translation
    long: Optional[str] = None
    short: Optional[str] = None
    exit: Optional[dict] = None


class RulesIn(BaseModel):
    long: Optional[str] = None
    short: Optional[str] = None
