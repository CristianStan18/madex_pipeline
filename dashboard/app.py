"""
MADEX dashboard - a read-only view of the live EA, served by the MADEX API.

This page holds no logic of its own: every number comes from the backend
(backend/madex_api), which reads the EA's logs into a database. Start the
backend first, then this page:

    cd backend     &&  uvicorn madex_api.main:app --port 8000
    cd dashboard   &&  streamlit run app.py

All times are broker server time.
"""
from __future__ import annotations

import time

import altair as alt
import pandas as pd
import requests
import streamlit as st

REASON_LABELS = {
    "taken": "Taken",
    "in_position": "Already in a trade",
    "spread_gate": "Spread too wide",
    "max_trades": "Daily cap reached",
    "out_of_session": "Outside session hours",
    "trading_disabled": "Algo trading off",
    "stops_too_close": "Stop too close",
    "send_failed": "Order rejected",
    "unknown": "Unknown",
}
EXIT_LABELS = {"sl": "Stop", "tp": "Target", "time": "Time limit", "other": "Other"}
GOOD, BAD, NEUTRAL = "#2a9d8f", "#d1495b", "#6c7a89"


# ---------------------------------------------------------------- API access
@st.cache_data(ttl=15, show_spinner=False)
def api(base: str, path: str, **params):
    r = requests.get(base.rstrip("/") + path,
                     params={k: v for k, v in params.items() if v is not None}, timeout=20)
    r.raise_for_status()
    return r.json()


VERDICTS = {
    "profitable_dev": ("Profitable on development data", "🟢"),
    "filter_helps": ("Improves the baseline, still loses money", "🟡"),
    "rejected": ("Rejected", "🔴"),
    "insufficient": ("Not enough trades to judge", "⚪"),
}


def run_label(k: str) -> str:
    """live -> Live; tester -> Strategy Tester; fwd-E5 -> Forward E5; tester-fwd-E5 -> Forward E5 (tester)."""
    if k == "live":
        return "Live"
    if k == "tester":
        return "Strategy Tester"
    if k.startswith("tester-fwd-"):
        return f"Forward {k[len('tester-fwd-'):]} (tester)"
    if k.startswith("fwd-"):
        return f"Forward {k[len('fwd-'):]}"
    return k


def verdict_text(v):
    text, icon = VERDICTS.get(v or "", (v or "failed", "⚪"))
    return f"{icon} {text}"


def call(base: str, method: str, path: str, params=None, body=None, timeout=330):
    """Uncached request, for anything that changes or must be fresh."""
    r = requests.request(method, base.rstrip("/") + path, params=params, json=body, timeout=timeout)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise RuntimeError(f"{r.status_code}: {detail}")
    return r.json()


SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "⚪"}
VERDICT_TEXT = {
    "supported": ("The tester history shows the same split", "🟢"),
    "not_supported": ("The tester history does not show this split", "🔴"),
    "too_few": ("Too few tester trades to judge", "⚪"),
    "no_history": ("No tester run to check against", "⚪"),
}
FIELD_TEXT = {"hour": "entry hour", "dir": "direction", "spread_atr": "spread ÷ ATR",
              "atr_pts": "ATR (pts)", "slope_atr": "EMA slope ÷ ATR", "body_atr": "candle body ÷ ATR"}


def condition_text(c: dict) -> str:
    name, lo, hi = FIELD_TEXT.get(c["field"], c["field"]), c.get("low"), c.get("high")
    if c["field"] == "dir" and lo == hi and lo in (1, -1):
        return "buys only" if lo == 1 else "sells only"
    num = lambda v: f"{v:g}"
    if lo is not None and hi is not None:
        return f"{name} = {num(lo)}" if lo == hi else f"{name} from {num(lo)} to {num(hi)}"
    if lo is not None:
        return f"{name} at least {num(lo)}"
    if hi is not None:
        return f"{name} at most {num(hi)}"
    return name


def fmt(x, nd=1, sign=False):
    if x is None:
        return "–"
    return f"{x:+,.{nd}f}" if sign else f"{x:,.{nd}f}"


# ---------------------------------------------------------------------- page
st.set_page_config(page_title="MADEX dashboard", page_icon="📈", layout="wide")

with st.sidebar:
    st.header("MADEX")
    base = st.text_input("API address", value="http://127.0.0.1:8000")

try:
    health = api(base, "/health")
    sources = api(base, "/sources")
except requests.RequestException as e:
    st.title("MADEX")
    st.error(f"The MADEX API is not answering at {base}.")
    st.code("cd backend\nuvicorn madex_api.main:app --port 8000", language="bash")
    st.caption(f"Details: {e}")
    st.stop()

if not sources:
    st.title("MADEX")
    where = health["log_dir"]
    if health["log_dir_exists"]:
        st.info(f"The API is running but has found no EA log files in {where} yet.")
    else:
        st.error(f"The API's log folder does not exist: {where}. "
                 "Set MADEX_LOG_DIR to the folder holding the EA's CSV files and restart it.")
    st.stop()

symbols = sorted({s["symbol"] for s in sources})
with st.sidebar:
    symbol = st.selectbox("Symbol", symbols, index=symbols.index("US30") if "US30" in symbols else 0)
    have = {s["source"]: s for s in sources if s["symbol"] == symbol}
    order = sorted(have, key=lambda k: (k.replace("tester-", "") != "live" and k != "tester",
                                        k.replace("tester-", ""), k.startswith("tester")))
    if len(order) <= 2:
        source = st.radio("Source", order, horizontal=True, format_func=run_label)
    else:
        source = st.selectbox("Run", order, format_func=run_label,
                              help="Live and Strategy Tester runs of the baseline EA, and one run per rule "
                                   "forward-tested with MADEX_RuleEA.")
    source_label = run_label(source)
    info = have[source]
    dmin, dmax = pd.to_datetime(info["first_day"]).date(), pd.to_datetime(info["last_day"]).date()
    rng = st.date_input("Dates", value=(dmin, dmax), min_value=dmin, max_value=dmax)
    d0, d1 = rng if isinstance(rng, tuple) and len(rng) == 2 else (dmin, dmax)
    st.divider()
    c1, c2 = st.columns(2)
    ses_start = c1.number_input("Session start", 0, 23, 15)
    ses_end = c2.number_input("Session end", 1, 24, 19)
    st.divider()
    auto = st.toggle("Refresh every 60 s", value=False)
    if st.button("Refresh now", width="stretch"):
        try:
            requests.post(base.rstrip("/") + "/ingest", timeout=60)
        except requests.RequestException:
            pass
        st.cache_data.clear()
        st.rerun()
    st.caption("Read-only. Times are broker server time.")

scope = dict(symbol=symbol, source=source, start=str(d0), end=str(d1))

with st.sidebar:
    st.divider()
    try:
        md = requests.get(base.rstrip("/") + "/report", timeout=60,
                          params=dict(scope, session_minutes=max(1, (ses_end - ses_start) * 60))).text
        st.download_button("Download report (.md)", md, width="stretch",
                           file_name=f"MADEX_{symbol}_{source}_{d0}_{d1}.md", mime="text/markdown",
                           help="Everything on every tab for the chosen dates, as one Markdown file.")
    except requests.RequestException:
        st.caption("The report could not be fetched from the API.")
S = api(base, "/summary", **scope)

st.title(f"{symbol} · " + {"live": "live run", "tester": "Strategy Tester run"}.get(
    source, source_label.replace("Forward", "forward test")))
if source.startswith("fwd-") or source.startswith("tester-fwd-"):
    FWD = api(base, f"/forward/{source}")
    if FWD["experiment"]:
        hold = FWD["holdout"]
        st.info(f"Rule from experiment #{FWD['experiment']} ({verdict_text(FWD['verdict'])}). Backtest: "
                f"{FWD['dev']['trades']} trades at {FWD['dev']['per_trade_pts']:+.1f} pts on development data"
                + (f", {hold['trades']} at {hold['per_trade_pts']:+.1f} on the holdout" if hold else
                   ", holdout not used") + ". This run is the rule's first data after both.")
st.caption(f"{d0} to {d1} · last log entry {info['last_entry']} server time · "
           f"database updated {health['last_ingest'] or 'never'}")

# ---- headline numbers
if S["trades"] == 0:
    st.info("No closed trades in this date range yet.")
else:
    k = st.columns(7)
    k[0].metric("Trades", f"{S['trades']:,}", help=f"{S['days']} trading days")
    k[1].metric("Net (pts)", fmt(S["net_pts"], 0, True))
    k[2].metric("Per trade (pts)", fmt(S["per_trade_pts"], 1, True))
    k[3].metric("Win rate", f"{fmt(S['win_rate'], 1)}%")
    k[4].metric("Profit factor", fmt(S["profit_factor"], 2))
    k[5].metric("Max drawdown (pts)", fmt(S["max_drawdown_pts"], 0))
    k[6].metric("Account result", fmt(S["account_result"], 2, True),
                help="Profit and loss in the account currency, after commission and swap.")
    if S["trades"] < 100:
        st.caption(f"Only {S['trades']} trades so far. With fewer than about 100, the per-trade "
                   "and win-rate figures are mostly noise.")

tab_over, tab_rev, tab_exp, tab_rsch, tab_dec, tab_exec, tab_up, tab_cmp, tab_tr = st.tabs(
    ["Overview", "Review", "Optimisation", "Research", "Decisions", "Execution", "Uptime", "Live vs tester",
     "Trades"])

# ------------------------------------------------------------------ overview
with tab_over:
    if S["trades"]:
        eq = pd.DataFrame(api(base, "/equity", **scope))
        eq["exit_time"] = pd.to_datetime(eq["exit_time"])
        left, right = st.columns([3, 2])
        with left:
            st.subheader("Cumulative result")
            ch = alt.Chart(eq).mark_line(color=NEUTRAL, strokeWidth=2).encode(
                x=alt.X("exit_time:T", title=None,
                        axis=alt.Axis(format="%d %b %H:%M", labelOverlap=True, tickCount=6)),
                y=alt.Y("equity:Q", title="Points"),
                tooltip=[alt.Tooltip("exit_time:T", title="Closed", format="%d %b %H:%M"),
                         alt.Tooltip("equity:Q", title="Cumulative pts", format=",.0f"),
                         alt.Tooltip("pnl_pts:Q", title="This trade", format="+,.0f")])
            zero = alt.Chart(pd.DataFrame({"y": [0]})).mark_rule(
                strokeDash=[4, 4], color=NEUTRAL, opacity=.6).encode(y="y:Q")
            st.altair_chart(ch + zero, width="stretch")
        with right:
            st.subheader("By day")
            by_day = pd.DataFrame(api(base, "/daily", **scope))
            by_day["day"] = pd.to_datetime(by_day["day"])
            few = len(by_day) <= 31          # few days: one labelled bar per day
            by_day["label"] = by_day["day"].dt.strftime("%d %b")
            if "holiday" not in by_day:
                by_day["holiday"] = None
            by_day["note"] = by_day["holiday"].fillna("")
            by_day["usual"] = by_day["holiday"].isna()
            x_enc = (alt.X("label:N", title=None, sort=None, axis=alt.Axis(labelAngle=0))
                     if few else alt.X("day:T", title=None))
            ch = alt.Chart(by_day).mark_bar().encode(
                x=x_enc,
                y=alt.Y("net_pts:Q", title="Points"),
                color=alt.condition("datum.net_pts >= 0", alt.value(GOOD), alt.value(BAD)),
                opacity=alt.condition("datum.usual", alt.value(1.0), alt.value(0.35)),
                tooltip=[alt.Tooltip("day:T", title="Day", format="%a %d %b"),
                         alt.Tooltip("net_pts:Q", title="Points", format="+,.0f"),
                         alt.Tooltip("trades:Q", title="Trades"),
                         alt.Tooltip("note:N", title="Holiday")])
            st.altair_chart(ch, width="stretch")
            hol = by_day[~by_day["usual"]]
            if len(hol):
                st.caption("Faded bars are holidays: " + "; ".join(
                    f"{d:%d %b} ({n})" for d, n in zip(hol["day"], hol["note"])))

        st.subheader("By hour of entry")
        skip_h = st.checkbox("Leave out US market holidays and early closes", value=False, key="skiph",
                             help="Those days are thin (wide spreads, little volume) and can distort "
                                  "the hourly figures.")
        by_h = pd.DataFrame(api(base, "/hourly", skip_us_holidays=skip_h, **scope)).rename(columns={
            "hour": "Hour", "trades": "Trades", "net_pts": "Net pts",
            "per_trade_pts": "Pts per trade", "win_rate": "Win %"})
        st.dataframe(by_h, hide_index=True, width="stretch",
                     column_config={"Net pts": st.column_config.NumberColumn(format="%+.0f"),
                                    "Pts per trade": st.column_config.NumberColumn(format="%+.1f"),
                                    "Win %": st.column_config.NumberColumn(format="%.1f")})

# -------------------------------------------------------------------- review
with tab_rev:
    if "live" not in have:
        st.info("The review covers live sessions, and there is no live data for this symbol yet.")
    else:
        live = have["live"]
        lmin = pd.to_datetime(live["first_day"]).date()
        lmax = pd.to_datetime(live["last_day"]).date()
        top = st.columns([2, 3, 2])
        rday = str(top[0].date_input("Session day", value=lmax, min_value=lmin, max_value=lmax,
                                     key="review_day"))
        try:
            llm_st = call(base, "GET", "/llm")
        except Exception:
            llm_st = dict(ready=False, model=None, base_url="?", key_set=False)
        if llm_st["ready"]:
            top[1].caption(f"Model: {llm_st['model']} at {llm_st['base_url']}"
                           + ("" if llm_st["key_set"] else " (no key set)"))
        else:
            top[1].warning("No model is set. Set MADEX_LLM_MODEL (and the key) before starting "
                           "the API. Flags below work without it.")
        ses_min = max(1, (ses_end - ses_start) * 60)
        if top[2].button("Run review", type="primary", width="stretch",
                         disabled=not llm_st["ready"]):
            with st.spinner("Asking the model…"):
                try:
                    made = call(base, "POST", "/reviews",
                                params=dict(symbol=symbol, day=rday, session_minutes=ses_min))
                    st.session_state["review_id"] = made["id"]
                except Exception as e:
                    st.error(f"The review could not be run: {e}")

        # ---- flags: decided by rule, shown whether or not a model has run
        try:
            F = call(base, "GET", "/facts", params=dict(symbol=symbol, day=rday,
                                                        session_minutes=ses_min))
        except Exception as e:
            F = None
            st.error(f"No facts for {rday}: {e}")
        if F:
            st.subheader("Operational flags")
            st.caption("Decided by fixed rules from the logs. No model is involved.")
            if not F["flags"]:
                st.success("Nothing flagged for this session.")
            for fl in F["flags"]:
                st.markdown(f"{SEVERITY_ICON.get(fl['severity'], '⚪')} {fl['text']}")

        # ---- the stored review for this day
        past = [r for r in call(base, "GET", "/reviews", params=dict(symbol=symbol))
                if r["day"] == rday and r["model"]]
        if not past:
            st.info("No model review has been run for this day yet.")
        else:
            ids = [r["id"] for r in past]
            pick = st.session_state.get("review_id")
            labels = {r["id"]: f"#{r['id']} · {r['created_at']} · {r['model']}"
                              + ("" if r["status"] == "ok" else " · failed") for r in past}
            rid = st.selectbox("Review", ids, index=ids.index(pick) if pick in ids else 0,
                               format_func=lambda i: labels[i]) if len(ids) > 1 else ids[0]
            R = call(base, "GET", f"/reviews/{rid}")

            st.subheader("Review")
            if R["status"] != "ok":
                st.error(f"The model call failed: {R['error']}")
            else:
                st.markdown(f"**{R['headline']}**")
                for line in R["operations"]:
                    st.markdown(f"- {line}")
                if R["ungrounded_numbers"]:
                    st.warning("These numbers in the text are not in the facts the model was "
                               "given, so treat the sentences containing them as unverified: "
                               + ", ".join(R["ungrounded_numbers"]))
                if R.get("skipped_repeats"):
                    st.caption("Dropped as repeats of earlier hypotheses (same split of trades): " + "; ".join(
                        f"“{x['title']}” repeats “{x['repeats']['title']}” ({x['repeats']['status']})"
                        for x in R["skipped_repeats"]))
                if R["anomalies"]:
                    st.markdown("**Anomalies**")
                    for a in R["anomalies"]:
                        ev = ", ".join(f"{k} = {R['facts'].get(k)}" for k in a["evidence"])
                        st.markdown(f"{SEVERITY_ICON.get(a['severity'], '⚪')} {a['what']}"
                                    + (f"  \n<small>{ev}</small>" if ev else ""),
                                    unsafe_allow_html=True)
                tok = (f" · {R['prompt_tokens']} + {R['completion_tokens']} tokens"
                       if R["prompt_tokens"] is not None else "")
                st.caption(f"Written by {R['model']} on {R['created_at']} in "
                           f"{(R['duration_ms'] or 0) / 1000:.1f} s{tok}. "
                           "Every figure was computed by code; the model wrote the wording.")

                st.subheader("Hypotheses")
                if not R["hypotheses"]:
                    st.caption("The model proposed none for this session.")
                for h in R["hypotheses"]:
                    with st.container(border=True):
                        state = {"proposed": "awaiting your decision", "approved": "approved",
                                 "rejected": "rejected"}[h["status"]]
                        st.markdown(f"**{h['title']}** · {state}")
                        st.write(h["statement"])
                        st.caption("Test: trades with " +
                                   " and ".join(condition_text(c) for c in h["conditions"]) +
                                   f" should do {h['expected']} than the rest.")
                        hist = h["history"] or {"verdict": "no_history"}
                        text, icon = VERDICT_TEXT.get(hist["verdict"], (hist["verdict"], "⚪"))
                        line = f"{icon} {text}."
                        if hist.get("trades_matching") is not None:
                            line += (f" Matching trades: {hist['trades_matching']:,} at "
                                     f"{fmt(hist.get('per_trade_matching'), 1, True)} pts each; "
                                     f"the rest: {hist['trades_other']:,} at "
                                     f"{fmt(hist.get('per_trade_other'), 1, True)}.")
                        if hist.get("t") is not None:
                            line += f" t = {hist['t']:+.2f}."
                        st.markdown(line)
                        if hist.get("note"):
                            st.caption(hist["note"])
                        if h["rationale"]:
                            st.caption(f"Model's reasoning: {h['rationale']}")
                        if h["refuted_if"]:
                            st.caption(f"Refuted if: {h['refuted_if']}")
                        b1, b2, b3 = st.columns([1, 1, 4])
                        note = b3.text_input("Note", value=h["note"] or "", key=f"note{h['id']}",
                                             label_visibility="collapsed",
                                             placeholder="Optional note on your decision")
                        for col, label, value in ((b1, "Approve", "approved"),
                                                  (b2, "Reject", "rejected")):
                            if col.button(label, key=f"{value}{h['id']}", width="stretch",
                                          disabled=h["status"] == value):
                                call(base, "POST", f"/hypotheses/{h['id']}/decision",
                                     body=dict(decision=value, note=note))
                                st.rerun()

            with st.expander("Facts the model was given"):
                st.dataframe(pd.DataFrame(
                    [{"Key": k, "Value": str(v)} for k, v in R["facts"].items()]),
                    hide_index=True, width="stretch", height=360)

        allh = call(base, "GET", "/hypotheses", params=dict(symbol=symbol))
        if allh:
            st.subheader("All hypotheses")
            st.dataframe(pd.DataFrame([{
                "Day": h["day"], "Title": h["title"], "Status": h["status"],
                "Tester check": (h["history"] or {}).get("verdict"),
                "Decided": h["decided_at"], "Note": h["note"]} for h in allh]),
                hide_index=True, width="stretch")

# --------------------------------------------------------------- experiments
with tab_exp:
    try:
        DS = call(base, "GET", "/experiments/dataset", params=dict(symbol=symbol))
    except Exception as e:
        DS = None
        st.error(f"The API did not answer: {e}")
    if DS and not DS["available"]:
        st.warning(f"No feature export for {symbol} in {DS['folder']}. Run MADEX_FeatureExport in the "
                   "Strategy Tester (real ticks), or point MADEX_FEATURES_DIR at the folder holding "
                   "the export, then restart the API.")
    elif DS:
        I, P = DS["info"], DS["protocol"]
        st.caption(
            f"Data: {I['file']}, {I['bars']:,} bars from {I['first'][:10]} to {I['last'][:10]}. "
            f"Development: first {I['dev_days']} trading days in {P['folds']} folds. "
            f"Holdout: {I['holdout_days']} days from {I['holdout_start']}, used once per rule. "
            f"A filter passes with t ≥ {P['min_t']:g}, better in {P['min_folds']} of {P['folds']} folds, "
            f"and at least {P['min_trades']} trades a side.")

        # ---- approved hypotheses
        approved = call(base, "GET", "/hypotheses", params=dict(symbol=symbol, status="approved"))
        all_exps = call(base, "GET", "/experiments", params=dict(symbol=symbol, limit=2000))
        exps = [e for e in all_exps if e.get("kind", "filter") == "filter"]
        tested = {e["hypothesis_id"] for e in exps if e["hypothesis_id"]}
        st.subheader("Approved hypotheses")
        if not approved:
            st.caption("None yet. Approve a hypothesis in the Review tab to test it here.")
        runs = call(base, "GET", "/research", params=dict(symbol=symbol))
        for h in approved:
            used = sum(1 for e in exps if e["hypothesis_id"] == h["id"])
            with st.container(border=True):
                c1, c2, c3 = st.columns([4, 1, 1])
                c1.markdown(f"**{h['title']}** · {h['statement']}")
                c1.caption(f"{used} of 6 experiments used.")
                if c2.button("Test as stated", key=f"test{h['id']}", width="stretch",
                             help="Your hypothesis's own conditions, as one rule."):
                    with st.spinner("Replaying the year…"):
                        try:
                            x = call(base, "POST", f"/hypotheses/{h['id']}/experiment")
                            st.session_state["exp_id"] = x["id"]
                            st.rerun()
                        except Exception as e:
                            st.error(f"The experiment could not run: {e}")
                if c3.button("Research", key=f"res{h['id']}", width="stretch", type="primary",
                             disabled=used >= 6,
                             help="Agent B drafts up to three rules that test this hypothesis; each is "
                                  "replayed and judged by the fixed protocol. It never sees the holdout."):
                    with st.spinner("Agent B is drafting rules, then each is replayed…"):
                        try:
                            call(base, "POST", f"/hypotheses/{h['id']}/research")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Research could not run: {e}")
                for r in [r for r in runs if r["hypothesis_id"] == h["id"]][:3]:
                    if r["status"] != "ok":
                        st.caption(f"Agent B, {r['created_at']}: failed ({r['error']})")
                        continue
                    lines = [f"Agent B, {r['created_at']} ({r['model']})" + (f": {r['note']}" if r["note"] else "")]
                    for p_ in r["proposals"]:
                        res = (verdict_text(p_["verdict"]) + f" (#{p_['experiment_id']})"
                               if p_["status"] == "tested" else f"skipped: {p_['reason']}")
                        lines.append(f"- **{p_['name']}**: {res}. _{p_['rationale']}_")
                    st.markdown("\n".join(lines))

        # ---- custom rule
        with st.expander("Test a rule of your own"):
            st.caption("The live EA's signal plus up to two filters. Leave a bound empty for no limit.")
            fields = list(DS["fields"])
            name = st.text_input("Name", value="my rule")
            filters = []
            for k in range(2):
                a, b_, c_ = st.columns([2, 1, 1])
                feat = a.selectbox(f"Filter {k + 1}", ["(none)"] + fields, key=f"ff{k}",
                                   format_func=lambda f: f if f == "(none)" else f"{f}: {DS['fields'][f]}")
                lo = b_.text_input("from", key=f"fl{k}")
                hi = c_.text_input("to", key=f"fh{k}")
                if feat != "(none)":
                    try:
                        filters.append(dict(feature=feat, low=float(lo) if lo.strip() else None,
                                            high=float(hi) if hi.strip() else None))
                    except ValueError:
                        st.error(f"Filter {k + 1}: the bounds must be numbers.")
            a, b_, c_, d_ = st.columns(4)
            mode = a.radio("Matching signals", ["keep", "exclude"], horizontal=True)
            tp = b_.number_input("Target (× ATR)", 0.1, 10.0, 1.0, 0.1)
            sl = c_.number_input("Stop (× ATR)", 0.1, 10.0, 1.0, 0.1)
            mb = d_.number_input("Time limit (bars)", 1, 240, 30)
            if st.button("Run experiment", type="primary"):
                spec = dict(name=name, filters=filters, mode=mode,
                            exit=dict(tp_atr=tp, sl_atr=sl, max_bars=int(mb)),
                            session_start=int(ses_start), session_end=int(ses_end))
                with st.spinner("Replaying the year…"):
                    try:
                        x = call(base, "POST", "/experiments", params=dict(symbol=symbol), body=spec)
                        st.session_state["exp_id"] = x["id"]
                        st.rerun()
                    except Exception as e:
                        st.error(f"The experiment could not run: {e}")

        # ---- registry
        st.subheader("All experiments")
        if not exps:
            st.caption("None run yet.")
        else:
            st.caption(f"{len(exps)} optimisation experiments, {len(all_exps)} tests in all on this data "
                       "(optimisation and research share one count). Every test counts: the more rules are "
                       "tried on the same data, the more likely one passes by chance, which is "
                       "what the holdout is for.")
            st.dataframe(pd.DataFrame([{
                "#": e["id"], "Name": e["name"],
                "By": "agent B" if e.get("proposer") == "agent_b" else "you",
                "Verdict": verdict_text(e["verdict"]),
                "Trades": e["trades"], "Pts per trade": e["per_trade_pts"],
                "Filter effect": e["split_difference"], "t": e["split_t"],
                "Holdout": "–" if e["holdout_held"] is None else ("held" if e["holdout_held"] else "failed"),
                "Test no.": e["n_on_dataset"]} for e in exps]),
                hide_index=True, width="stretch",
                column_config={"Pts per trade": st.column_config.NumberColumn(format="%+.1f"),
                               "Filter effect": st.column_config.NumberColumn(format="%+.1f")})

            ids = [e["id"] for e in exps]
            pick = st.session_state.get("exp_id")
            eid = st.selectbox("Details for", ids, index=ids.index(pick) if pick in ids else 0,
                               format_func=lambda i: next(f"#{e['id']} · {e['name']}" for e in exps if e["id"] == i))
            X = call(base, "GET", f"/experiments/{eid}")
            if X["error"]:
                st.error(f"This experiment failed: {X['error']}")
            else:
                st.markdown(f"### {verdict_text(X['verdict'])}")
                st.write(X["dev"]["reason"])
                if X.get("rationale"):
                    st.caption(f"Agent B's reasoning: {X['rationale']}")
                def _ftext(f):
                    lo, hi = f["low"], f["high"]
                    if lo is not None and lo == hi:
                        return f"{f['feature']} = {lo:g}"
                    return (f"{f['feature']}" + (f" ≥ {lo:g}" if lo is not None else "")
                            + (f" and ≤ {hi:g}" if lo is not None and hi is not None else
                               (f" ≤ {hi:g}" if hi is not None else "")))
                f_text = " and ".join(_ftext(f) for f in X["spec"]["filters"])
                st.caption(("Filter: " + ("keep" if X["spec"]["mode"] == "keep" else "exclude")
                            + f" signals with {f_text}. " if f_text else "No filter: the baseline itself. ")
                           + f"Exit: target {X['spec']['exit']['tp_atr']:g}× ATR, stop "
                           f"{X['spec']['exit']['sl_atr']:g}× ATR, {X['spec']['exit']['max_bars']} bars. "
                           f"Test number {X['n_on_dataset']} on this data.")
                sp, al = X["dev"]["split"], X["dev"]["standalone"]
                left, right = st.columns(2)
                with left:
                    st.markdown("**As a strategy** (development data)")
                    st.dataframe(pd.DataFrame(
                        [{"Fold": f"Fold {f['fold']}", "Trades": f["trades"], "Pts per trade": f["per_trade_pts"]}
                         for f in al["folds"]] +
                        [{"Fold": "All", "Trades": al["trades"], "Pts per trade": al["per_trade_pts"]}]),
                        hide_index=True, width="stretch",
                        column_config={"Pts per trade": st.column_config.NumberColumn(format="%+.1f")})
                    st.caption(f"Win rate {al['win_rate']}%, profit factor {al['profit_factor']}, "
                               f"t across days {al['t_days']}.")
                with right:
                    if sp.get("applicable"):
                        st.markdown("**Filter effect on the baseline's trades**")
                        st.dataframe(pd.DataFrame(
                            [{"Fold": f"Fold {f['fold']}", "Kept": f["kept_per_trade"], "Rest": f["other_per_trade"],
                              "Difference": f["difference"]} for f in sp["folds"]] +
                            [{"Fold": "All", "Kept": sp["kept"]["per_trade_pts"], "Rest": sp["other"]["per_trade_pts"],
                              "Difference": sp["difference"]}]),
                            hide_index=True, width="stretch",
                            column_config={c: st.column_config.NumberColumn(format="%+.1f")
                                           for c in ("Kept", "Rest", "Difference")})
                        st.caption(f"Kept {sp['kept']['trades']:,} trades, rest {sp['other']['trades']:,}; "
                                   f"t = {sp['t']}, better in {sp['folds_better']} of 4 folds.")
                if X["holdout"]:
                    H = X["holdout"]
                    st.markdown(("🟢 " if H["held"] else "🔴 ") + f"**Holdout ({X['holdout_at']}):** {H['reason']}")
                    st.caption(f"{H['standalone']['trades']} trades at {H['standalone']['per_trade_pts']} pts each"
                               + (f"; filter effect {H['split']['difference']:+.1f} pts."
                                  if H["split"].get("applicable") and H["split"]["difference"] is not None else "."))
                elif X["verdict"] in ("filter_helps", "profitable_dev"):
                    st.info("This rule passed on development data. The holdout can be used once for it, "
                            "and the result is final.")
                    if st.button("Run on the holdout", type="primary"):
                        try:
                            call(base, "POST", f"/experiments/{eid}/holdout")
                            st.rerun()
                        except Exception as e:
                            st.error(str(e))

# ------------------------------------------------------------------- research
with tab_rsch:
    try:
        DSR = call(base, "GET", "/experiments/dataset", params=dict(symbol=symbol))
        VOC = call(base, "GET", "/rules/vocabulary")
    except Exception as e:
        DSR = None
        st.error(f"The API did not answer: {e}")
    if DSR and not DSR["available"]:
        st.warning(f"No feature export for {symbol} in {DSR['folder']}; research runs on it.")
    elif DSR:
        I = DSR["info"]
        st.caption("Research tests NEW entry ideas against the year of history. Each idea is written in the "
                   "rule language, checked by you, then replayed with the same session, spread gate and "
                   f"fill model as the live EA. Data: {I['file']}, development to {I['holdout_start']}, "
                   "holdout after it, used once per rule. An idea passes if it makes money per trade "
                   "with t ≥ 2 across days and in 3 of 4 folds.")

        def show_check(long_text, short_text, key):
            """Live wording and errors, computed by code from the rule text."""
            if not (long_text or "").strip() and not (short_text or "").strip():
                return False
            chk = call(base, "POST", "/rules/check", body=dict(long=long_text, short=short_text))
            ok = True
            for side in ("long", "short"):
                r = chk.get(side)
                if r is None:
                    continue
                if r["ok"]:
                    st.markdown(f"**{side.capitalize()}:** {r['words']}")
                else:
                    ok = False
                    st.error(f"{side.capitalize()} rule: {r['error']}")
            return ok

        # ---- new idea
        st.subheader("Describe an idea")
        text = st.text_area("Your idea, in your own words", height=90, key="idea_text",
                            placeholder="e.g. sell when EMA 10 and EMA 20 cross below EMA 50 while "
                                        "EMA 50 is already below EMA 100")
        if st.button("Translate", type="primary", disabled=len(text.strip()) < 5):
            with st.spinner("Translating into the rule language…"):
                try:
                    st.session_state["idea_id"] = call(base, "POST", "/ideas", params=dict(symbol=symbol),
                                                       body=dict(text=text))["id"]
                    st.rerun()
                except Exception as e:
                    st.error(f"The idea could not be translated: {e}")

        # ---- ideas
        all_ideas = call(base, "GET", "/ideas", params=dict(symbol=symbol))
        idea_runs = call(base, "GET", "/idea-runs", params=dict(symbol=symbol)) if all_ideas else []
        if all_ideas:
            st.subheader("Ideas")
            STATUS = {"draft": "📝 waiting for your check", "confirmed": "✅ confirmed",
                      "rejected": "❌ rejected", "not_expressible": "⚠️ cannot be written yet",
                      "failed": "⚠️ translation failed"}
            for idea in all_ideas[:8]:
                open_now = idea["id"] == st.session_state.get("idea_id") or idea["status"] == "draft"
                with st.expander(f"#{idea['id']} · {idea['text'][:90]} · {STATUS.get(idea['status'], idea['status'])}",
                                 expanded=open_now):
                    st.markdown(f"> {idea['text']}")
                    if idea["status"] == "failed":
                        st.error(idea["error"])
                    if idea["missing"]:
                        st.warning("The rule language cannot express this yet. Missing: "
                                   + "; ".join(idea["missing"]) + ". You can still write a rule yourself below.")
                    if idea["assumptions"]:
                        st.info("Readings the translator had to choose:\n\n"
                                + "\n".join(f"- {a}" for a in idea["assumptions"]))
                    lg = st.text_input("Long rule", value=idea["long_rule"] or "", key=f"il{idea['id']}")
                    sh = st.text_input("Short rule", value=idea["short_rule"] or "", key=f"is{idea['id']}")
                    st.caption("What will run, in words written by code (not by the model):")
                    valid = show_check(lg, sh, f"c{idea['id']}")
                    changed = (lg.strip() or None) != idea["long_rule"] or (sh.strip() or None) != idea["short_rule"]
                    b1, b2, b3 = st.columns(3)
                    if b1.button("Confirm" + (" edited rules" if changed else ""), key=f"ic{idea['id']}",
                                 disabled=not valid or (idea["status"] == "confirmed" and not changed),
                                 width="stretch"):
                        try:
                            call(base, "POST", f"/ideas/{idea['id']}/confirm",
                                 body=dict(edit=changed, long=lg, short=sh))
                            st.session_state["idea_id"] = idea["id"]
                            st.rerun()
                        except Exception as e:
                            st.error(str(e))
                    if b2.button("Reject", key=f"ir{idea['id']}", width="stretch",
                                 disabled=idea["status"] == "rejected"):
                        call(base, "POST", f"/ideas/{idea['id']}/reject")
                        st.rerun()
                    tested = bool(idea["experiments"]) and not changed
                    if b3.button("Tested" if tested and idea["status"] == "confirmed" else "Test",
                                 key=f"it{idea['id']}", type="primary", width="stretch",
                                 disabled=idea["status"] != "confirmed" or changed or tested):
                        with st.spinner("Replaying the year…"):
                            try:
                                x = call(base, "POST", f"/ideas/{idea['id']}/test")
                                st.session_state["sig_id"] = x["id"]
                                st.rerun()
                            except Exception as e:
                                st.error(str(e))
                    if idea["experiments"]:
                        st.caption("Tested: " + ", ".join(f"#{t['id']} {verdict_text(t['verdict'])}"
                                                          for t in idea["experiments"]))
                        used = len(idea["experiments"])
                        a1, a2 = st.columns([3, 1])
                        a1.caption(f"{used} of 6 experiments used on this idea. Agent B proposes other readings "
                                   "of it (the ones the translator listed, or numbers you left open). Code "
                                   "rejects any that read an indicator your idea does not use. It never sees "
                                   "the holdout.")
                        if a2.button("Agent B: other readings", key=f"ib{idea['id']}", width="stretch",
                                     disabled=idea["status"] != "confirmed" or used >= 6):
                            with st.spinner("Agent B is drafting readings, then each is replayed…"):
                                try:
                                    call(base, "POST", f"/ideas/{idea['id']}/research")
                                    st.session_state["idea_id"] = idea["id"]
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Agent B could not run: {e}")
                        for r in [r for r in idea_runs if r["idea_id"] == idea["id"]][:3]:
                            if r["status"] != "ok":
                                st.caption(f"Agent B, {r['created_at']}: failed ({r['error']})")
                                continue
                            lines = [f"Agent B, {r['created_at']} ({r['model']})"
                                     + (f": {r['note']}" if r["note"] else "")]
                            if not r["proposals"] and not r["note"]:
                                lines.append("- proposed nothing")
                            for p_ in r["proposals"]:
                                res = (verdict_text(p_["verdict"]) + f" (#{p_['experiment_id']})"
                                       if p_["status"] == "tested" else f"skipped: {p_['reason']}")
                                rule_ = " · ".join(f"{k}: `{p_[k]}`" for k in ("long", "short") if p_.get(k))
                                lines.append(f"- **{p_['name']}**: {res}. _{p_['rationale']}_"
                                             + (f"  \n  {rule_}" if rule_ else ""))
                            st.markdown("\n".join(lines))

        # ---- a rule written directly
        with st.expander("Write a rule directly"):
            st.caption("For when you already know the rule. See the language reference below.")
            dl = st.text_input("Long rule", key="dl", placeholder="e.g. cross_above(close, ema(50)) and rsi(14) < 70")
            dsh = st.text_input("Short rule", key="dsh")
            ok = show_check(dl, dsh, "direct")
            a, b_, c_, d_ = st.columns(4)
            nm = a.text_input("Name", value="my signal", key="dname")
            tp = b_.number_input("Target (× ATR)", 0.1, 10.0, 1.0, 0.1, key="dtp")
            sl = c_.number_input("Stop (× ATR)", 0.1, 10.0, 1.0, 0.1, key="dsl")
            mb = d_.number_input("Time limit (bars)", 1, 240, 30, key="dmb")
            if st.button("Run", type="primary", disabled=not ok, key="drun"):
                with st.spinner("Replaying the year…"):
                    try:
                        x = call(base, "POST", "/signals", params=dict(symbol=symbol),
                                 body=dict(name=nm, long=dl or None, short=dsh or None,
                                           exit=dict(tp_atr=tp, sl_atr=sl, max_bars=int(mb)),
                                           session_start=int(ses_start), session_end=int(ses_end)))
                        st.session_state["sig_id"] = x["id"]
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))

        with st.expander("Forward testing and the parity check"):
            st.markdown(
                "**MADEX_RuleEA** trades any rule file. Each research result below has a *Rule file* button; "
                "save the file in `Common\\Files\\MADEX_Rules`, attach the EA to an M1 chart and enter the "
                "file name. Its logs go next to the baseline's under their own run name, so the dashboard "
                "shows each forward test separately, with what the backtest expected.\n\n"
                "**Parity check first.** Run the EA on `baseline.rule` in the Strategy Tester over the same "
                "dates and settings as MADEX_BaselineEA, then compare the two tester runs in *Live vs tester*. "
                "They should take the same trades; if they do, the EA computes rules as the backtest does.")
            cap = st.number_input("Daily cap in baseline.rule (match MADEX_BaselineEA's)", 0, 500, 15, key="bcap")
            try:
                btxt = requests.get(base.rstrip("/") + "/rulefiles/baseline",
                                    params=dict(max_trades_day=int(cap)), timeout=30).text
                st.download_button("baseline.rule", btxt, file_name="baseline.rule", mime="text/plain")
            except requests.RequestException:
                st.caption("The baseline rule file could not be fetched.")

        with st.expander("Rule language reference"):
            st.code(VOC["grammar"], language="text")
            st.dataframe(pd.DataFrame([{"Series": k, "Meaning": v} for k, v in VOC["series"].items()]),
                         hide_index=True, width="stretch")

        # ---- research results
        sig_exps = call(base, "GET", "/experiments", params=dict(symbol=symbol, kind="signal", limit=2000))
        st.subheader("Research results")
        if not sig_exps:
            st.caption("None yet.")
        else:
            n_all = len(call(base, "GET", "/experiments", params=dict(symbol=symbol, limit=2000)))
            st.caption(f"{len(sig_exps)} research tests, {n_all} tests in all on this data.")
            st.dataframe(pd.DataFrame([{
                "#": e["id"], "Name": e["name"], "By": "agent B" if e.get("proposer") == "agent_b" else "you",
                "Verdict": verdict_text(e["verdict"]),
                "Trades": e["trades"], "Pts per trade": e["per_trade_pts"],
                "Holdout": "–" if e["holdout_held"] is None else ("held" if e["holdout_held"] else "failed"),
                "Test no.": e["n_on_dataset"]} for e in sig_exps]),
                hide_index=True, width="stretch",
                column_config={"Pts per trade": st.column_config.NumberColumn(format="%+.1f")})
            ids = [e["id"] for e in sig_exps]
            pick = st.session_state.get("sig_id")
            sid = st.selectbox("Details for", ids, index=ids.index(pick) if pick in ids else 0, key="sigpick",
                               format_func=lambda i: next(f"#{e['id']} · {e['name']}" for e in sig_exps if e["id"] == i))
            X = call(base, "GET", f"/experiments/{sid}")
            if X["error"]:
                st.error(f"This test failed: {X['error']}")
            else:
                D = X["dev"]
                st.markdown(f"### {verdict_text(X['verdict'])}")
                st.write(D["reason"])
                if X.get("proposer") == "agent_b" and X.get("rationale"):
                    st.caption(f"Proposed by agent B as another reading of idea #{X['idea_id']}: {X['rationale']}")
                for side in ("long", "short"):
                    if D["words"].get(side):
                        st.markdown(f"**{side.capitalize()}:** {D['words'][side]}")
                        st.code(X["spec"][side], language="text")
                ex = X["spec"]["exit"]
                st.caption(f"Exit: target {ex['tp_atr']:g}× ATR, stop {ex['sl_atr']:g}× ATR, {ex['max_bars']} bars. "
                           f"{D['signals']:,} signals on development data; {D['parameters']} chosen numbers in the "
                           f"rule. Test number {X['n_on_dataset']} on this data.")
                al, ref = D["standalone"], D["reference"]
                st.dataframe(pd.DataFrame(
                    [{"Fold": f"Fold {a_['fold']}", "Trades": a_["trades"], "Pts per trade": a_["per_trade_pts"],
                      "Baseline pts per trade": r_["per_trade_pts"]} for a_, r_ in zip(al["folds"], ref["folds"])] +
                    [{"Fold": "All", "Trades": al["trades"], "Pts per trade": al["per_trade_pts"],
                      "Baseline pts per trade": ref["per_trade_pts"]}]),
                    hide_index=True, width="stretch",
                    column_config={c: st.column_config.NumberColumn(format="%+.1f")
                                   for c in ("Pts per trade", "Baseline pts per trade")})
                st.caption(f"Win rate {al['win_rate']}%, profit factor {al['profit_factor']}, t across days "
                           f"{al['t_days']}. The baseline column is the live EA's rule over the same days, "
                           "for reference.")
                rc1, rc2 = st.columns([3, 1])
                rc1.caption("Forward-test this rule live with MADEX_RuleEA: save the rule file in "
                            "Common\\Files\\MADEX_Rules and give its name to the EA. Its trades show up "
                            f"as the run \"Forward E{sid}\".")
                try:
                    rtext = requests.get(base.rstrip("/") + f"/experiments/{sid}/rulefile", timeout=30).text
                    rc2.download_button("Rule file", rtext, file_name=f"E{sid}.rule", mime="text/plain",
                                        width="stretch", key=f"rf{sid}")
                except requests.RequestException:
                    rc2.caption("Rule file unavailable.")
                if X["holdout"]:
                    H = X["holdout"]
                    st.markdown(("🟢 " if H["held"] else "🔴 ") + f"**Holdout ({X['holdout_at']}):** {H['reason']}")
                    st.caption(f"{H['standalone']['trades']} trades at {H['standalone']['per_trade_pts']} pts each.")
                elif X["verdict"] == "profitable_dev":
                    st.info("This idea passed on development data. The holdout can be used once for it, "
                            "and the result is final.")
                    if st.button("Run on the holdout", type="primary", key="sighold"):
                        try:
                            call(base, "POST", f"/experiments/{sid}/holdout")
                            st.rerun()
                        except Exception as e:
                            st.error(str(e))

# ----------------------------------------------------------------- decisions
with tab_dec:
    D = api(base, "/decisions", **scope)
    if not D["by_reason"]:
        st.info("No decision log in this date range.")
    else:
        a, b, c, d_ = st.columns(4)
        a.metric("Signals in session", f"{D['signals_in_session']:,}")
        b.metric("Taken", f"{D['taken']:,}")
        c.metric("Taken share", f"{fmt(D['taken_share'], 1)}%")
        d_.metric("Signals outside session", f"{D['signals_outside_session']:,}")

        left, right = st.columns(2)
        with left:
            st.subheader("What happened to each in-session signal")
            rc = pd.DataFrame([r for r in D["by_reason"] if r["reason"] != "out_of_session"])
            if len(rc):
                rc["Outcome"] = rc["reason"].map(lambda r: REASON_LABELS.get(r, r))
                ch = alt.Chart(rc).mark_bar(color=NEUTRAL).encode(
                    y=alt.Y("Outcome:N", sort="-x", title=None),
                    x=alt.X("signals:Q", title="Signals"),
                    tooltip=["Outcome", alt.Tooltip("signals:Q", title="Signals")])
                st.altair_chart(ch, width="stretch")
        with right:
            st.subheader("Signals by hour")
            hh = pd.DataFrame(D["by_hour"]).melt("hour", ["taken", "skipped"],
                                                 var_name="State", value_name="Signals")
            hh["State"] = hh["State"].str.capitalize()
            ch = alt.Chart(hh).mark_bar().encode(
                x=alt.X("hour:O", title="Hour (server time)", axis=alt.Axis(labelAngle=0)),
                y=alt.Y("Signals:Q", title="Signals"),
                color=alt.Color("State:N", title=None,
                                scale=alt.Scale(domain=["Taken", "Skipped"],
                                                range=[GOOD, "#c9d1d9"])),
                tooltip=[alt.Tooltip("hour:O", title="Hour"), "State", "Signals"])
            st.altair_chart(ch, width="stretch")

        if D["faults"]:
            st.subheader("Signals lost to a fault")
            st.caption("These were skipped because something was wrong, not because a rule said so.")
            st.dataframe(pd.DataFrame(D["faults"]), hide_index=True, width="stretch")

# ----------------------------------------------------------------- execution
with tab_exec:
    E = api(base, "/execution", **scope)
    if not E["trades"]:
        st.info("No trades in this date range.")
    else:
        a, b, c, d_ = st.columns(4)
        a.metric("Entry slippage", f"{fmt(E['entry_slip_pts'], 2, True)} pts",
                 help="Average. Positive means filled worse than the price requested.")
        b.metric("Stops: miss vs planned", f"{fmt(E['stop_miss_pts'], 2, True)} pts",
                 help="Average. Positive means the stop filled beyond its level.")
        c.metric("Targets: miss vs planned", f"{fmt(E['target_miss_pts'], 2, True)} pts",
                 help="Average. Negative means the target filled better than its level.")
        d_.metric("Typical hold", f"{fmt(S['median_hold_secs'], 0)} s")
        if E["matched"] < E["trades"]:
            st.caption(f"{E['trades'] - E['matched']} of {E['trades']} trades have no matching "
                       "decision row, so they are left out of the slippage figures.")

        left, right = st.columns(2)
        with left:
            st.subheader("How trades ended")
            kinds = pd.DataFrame(E["by_exit"])
            kinds["exit_kind"] = kinds["exit_kind"].map(lambda v: EXIT_LABELS.get(v, v))
            kinds = kinds.rename(columns={"exit_kind": "Exit", "trades": "Trades",
                                          "average_pts": "Average", "worst_pts": "Worst",
                                          "best_pts": "Best"})
            st.dataframe(kinds, hide_index=True, width="stretch",
                         column_config={c_: st.column_config.NumberColumn(format="%+.1f")
                                        for c_ in ("Average", "Worst", "Best")})
        with right:
            st.subheader("Cost against opportunity at entry")
            if E["spread_atr"]:
                ch = alt.Chart(pd.DataFrame({"spread_atr": E["spread_atr"]})).mark_bar(
                    color=NEUTRAL).encode(
                    x=alt.X("spread_atr:Q", bin=alt.Bin(maxbins=20), title="Spread ÷ ATR"),
                    y=alt.Y("count():Q", title="Trades"),
                    tooltip=[alt.Tooltip("count():Q", title="Trades")])
                st.altair_chart(ch, width="stretch")

        if E["largest_exit_misses"]:
            st.subheader("Largest exit misses")
            st.dataframe(pd.DataFrame(E["largest_exit_misses"]), hide_index=True, width="stretch")

# -------------------------------------------------------------------- uptime
with tab_up:
    U = api(base, "/uptime", **scope, session_minutes=max(1, (ses_end - ses_start) * 60))
    if not U["has_heartbeat"]:
        st.info("No heartbeat data for this run. It is written by MADEX_BaselineEA v1.01 and "
                "later, live only; without it, a quiet period cannot be told apart from the "
                "EA being off.")
    else:
        a, b = st.columns(2)
        a.metric("EA running during session", f"{fmt(U['running_pct'], 1)}%")
        b.metric("Able to trade during session", f"{fmt(U['able_pct'], 1)}%",
                 help="Running, connected to the broker and Algo Trading switched on.")
        per = pd.DataFrame(U["days"]).rename(columns={
            "day": "Day", "running_pct": "Running %", "able_pct": "Able to trade %"})
        st.dataframe(per, hide_index=True, width="stretch",
                     column_config={c_: st.column_config.ProgressColumn(
                         format="%.0f%%", min_value=0, max_value=100)
                         for c_ in ("Running %", "Able to trade %")})

# ------------------------------------------------------------ live vs tester
with tab_cmp:
    others = [k for k in order if k != source]
    if not others:
        st.info("This needs a second run of the same symbol to compare with, such as a Strategy Tester run.")
    else:
        # live -> its tester run; a forward run -> its tester run; the baseline's tester run ->
        # the rule EA's tester run on baseline.rule (the parity check)
        mine = {"live": "tester", "tester": "tester-fwd-baseline"}.get(
            source, "tester-" + source if source.startswith("fwd-") else None)
        other = st.selectbox("Compare with", others, format_func=run_label,
                             index=others.index(mine) if mine in others else 0,
                             help="For the parity check, compare the baseline's tester run with the tester "
                                  "run of MADEX_RuleEA on baseline.rule: the trades should be the same.")
        C = api(base, "/compare", symbol=symbol, a=source, b=other)
        rows = [(source_label, C["live"])]
        if C["tester_same_days"]:
            rows.append((f"{run_label(other)}, same days", C["tester_same_days"]))
        rows.append((f"{run_label(other)}, whole run", C["tester_all"]))
        table = pd.DataFrame([{"Run": n, "Trades": s["trades"], "Pts per trade": s["per_trade_pts"],
                               "Win %": s["win_rate"], "Net pts": s["net_pts"],
                               "Profit factor": s["profit_factor"]} for n, s in rows])
        st.dataframe(table, hide_index=True, width="stretch",
                     column_config={"Pts per trade": st.column_config.NumberColumn(format="%+.1f"),
                                    "Win %": st.column_config.NumberColumn(format="%.1f"),
                                    "Net pts": st.column_config.NumberColumn(format="%+.0f"),
                                    "Profit factor": st.column_config.NumberColumn(format="%.2f")})
        if not C["tester_same_days"]:
            st.warning(f"{run_label(other)} ends {C['tester_last_day']} and does not cover this run's "
                       "days. Run it over the same dates to compare trade by trade.")
        else:
            x, y, z = st.columns(3)
            x.metric("Trades in both", f"{len(C['matched']):,}")
            y.metric(f"Only in {source_label}", f"{C['live_only']:,}")
            z.metric(f"Only in {run_label(other)}", f"{C['tester_only']:,}")
            if C["matched"]:
                m = pd.DataFrame(C["matched"]).rename(columns=lambda c_: c_.replace("_live", " (this run)")
                                                      .replace("_tester", " (other)"))
                diff = (m["pnl_pts (this run)"] - m["pnl_pts (other)"]).mean()
                st.caption(f"On matched trades, this run minus the other averages {diff:+.1f} points per trade.")
                st.dataframe(m, hide_index=True, width="stretch")

# -------------------------------------------------------------------- trades
with tab_tr:
    if S["trades"]:
        T = pd.DataFrame(api(base, "/trades", **scope, limit=5000))
        cols = ["entry_time", "exit_time", "dir", "entry_price", "exit_price", "exit_kind",
                "pnl_pts", "profit", "held_secs", "slip_pts", "exit_miss_pts", "spread_atr", "lots"]
        st.dataframe(T[cols], hide_index=True, width="stretch", height=520)
        if S["trades"] > len(T):
            st.caption(f"Showing the latest {len(T):,} of {S['trades']:,} trades.")
        st.download_button("Download as CSV", T[cols].to_csv(index=False),
                           file_name=f"{symbol}_{source}_trades_{d0}_{d1}.csv", mime="text/csv")

if auto:
    time.sleep(60)
    st.cache_data.clear()
    st.rerun()
