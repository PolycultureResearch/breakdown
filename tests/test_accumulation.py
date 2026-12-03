"""Roadmap S26: stocks that accumulate their flows.

Deterministic weekly worlds from `tests/synthetic.py` (design Appendix A.1's
two-class pipeline). Nothing here fits a model: the window decomposition of
an accumulating stock is arithmetic on observed series, so every test in this
module runs in the fast loop.
"""

import json
import logging

import numpy as np
import pandas as pd
import pytest
from synthetic import ACC_STALL, acc_week, acc_windows, load_world, pipeline_world

from breakdown.engine.model import fit_metric
from breakdown.engine.rca import (
    MAX_ACCUMULATION_PATHS,
    _accumulation_shapley,
    _replay_gap,
    e_folding_periods,
    run_rca,
)
from breakdown.engine.simulate import ScenarioRequest, run_scenario
from breakdown.engine.windows import node_window_value
from breakdown.loading import (
    IDENTITY_DRIFT,
    accumulation_identity_check,
    stock_period_problems,
)
from breakdown.parser import Parser

FLOWS = """
metrics:
  - {name: leads, source: w.leads, grain: week}
  - {name: closed_deals, source: w.closed_deals, grain: week}
  - {name: fast_exits, source: w.fast_exits, grain: week}
  - {name: slow_exits, source: w.slow_exits, grain: week}
"""


def tree(accumulates: str, extra: str = "") -> str:
    return (
        FLOWS
        + f"""  - name: open_deals
    source: w.open_deals
    grain: week
    kind: stock
    accumulates: {accumulates}
"""
        + extra
    )


FORM_F = tree("{inflows: [leads], outflows: [closed_deals]}")
FORM_F_TWO_OUT = tree("{inflows: [leads], outflows: [fast_exits, slow_exits]}")
FORM_R = tree("{inflows: [leads], exit_rate: deal_exit_rate}")
FORM_R_OUT = tree("{inflows: [leads], outflows: [closed_deals], exit_rate: deal_exit_rate}")
# A child the stock feeds through an exact identity, so the ranking has a hop
# to pass through and nothing is fitted.
VALUE_CHILD = """  - {name: deal_size, source: w.deal_size, grain: week}
  - name: pipeline_value
    grain: week
    kind: stock
    formula: open_deals * deal_size
    parents: [open_deals, deal_size]
"""


def world(**kw) -> pd.DataFrame:
    frame = pipeline_world(**kw)
    frame["deal_size"] = 1000.0 + np.random.default_rng(3).normal(0, 5, len(frame))
    return frame


def rca(text, frame, target="open_deals", **windows):
    parser, data = load_world(text, frame)
    out = run_rca(
        parser.dag,
        data,
        {},
        target,
        reference_sensitivity=False,
        **(windows or acc_windows()),
    )
    return parser, data, out


def total(node) -> float:
    terms = [c["estimate"] for c in node["contributions"]]
    return node["components"]["momentum"]["estimate"] + sum(terms) + node["unexplained"]


# --- The identity closes and the attribution sums exactly ---------------------


@pytest.mark.parametrize(
    "text, status",
    [
        (FORM_F, "measured"),
        (FORM_F_TWO_OUT, "measured"),
        (FORM_R, "definitional"),
        (FORM_R_OUT, "measured"),
    ],
)
@pytest.mark.parametrize("kw", [{}, {"stall": 1.6}, {"surge": 1.4}])
def test_momentum_plus_paths_plus_residual_is_the_gap(text, status, kw):
    _, _, out = rca(text, world(**kw))
    node = out["nodes"]["open_deals"]
    assert node["status"] == "ok" and node["attribution_method"] == "accumulation"
    assert total(node) == pytest.approx(node["gap"], abs=1e-9)
    assert node["unexplained_status"] == status
    # The world obeys its identity, so the replay reproduces the stock.
    assert node["unexplained"] == pytest.approx(0.0, abs=1e-9)
    assert node["accumulation"]["replayed_gap"] == pytest.approx(node["gap"], abs=1e-9)


def test_the_paths_are_the_parents_in_declared_order_with_their_roles():
    parser, _, out = rca(FORM_F_TWO_OUT, world(stall=1.6))
    assert list(parser.dag.predecessors("open_deals")) == ["leads", "fast_exits", "slow_exits"]
    roles = [(c["parent"], c["path"]) for c in out["nodes"]["open_deals"]["contributions"]]
    assert roles == [("leads", "inflow"), ("fast_exits", "outflow"), ("slow_exits", "outflow")]
    parser, _, out = rca(FORM_R, world(stall=1.6))
    roles = [(c["parent"], c["path"]) for c in out["nodes"]["open_deals"]["contributions"]]
    assert roles == [("leads", "inflow"), ("deal_exit_rate", "exit_rate")]


def test_form_f_is_linear_so_each_path_is_its_own_tent_weighted_deviation():
    """Design §3.1: under Form F every interaction is zero, and a path's
    Shapley value is its deviation from baseline against the tent."""
    _, data, out = rca(FORM_F, world(stall=1.6))
    node = out["nodes"]["open_deals"]
    frame = world(stall=1.6).set_index("date")
    span = frame.loc[acc_week(32) : acc_week(45)]
    m, n = 8, 6
    weights = np.r_[np.full(m, -1 / m), np.full(n, 1 / n)]
    tent = np.cumsum(weights[::-1])[::-1]
    for c in node["contributions"]:
        sign = 1 if c["path"] == "inflow" else -1
        vals = span[c["parent"]].to_numpy()
        expected = sign * (vals - vals[:m].mean()) @ tent
        assert c["estimate"] == pytest.approx(expected, rel=1e-9)


def test_a_write_off_outside_the_flows_is_the_measured_residual():
    """Form F keeps the stock's own residual: 40 deals removed in the stall's
    first week, outside every flow, lowers every later level by 40, so the
    analysis window's mean carries all of it."""
    _, _, out = rca(FORM_F, world(writeoff=40))
    node = out["nodes"]["open_deals"]
    assert node["unexplained_status"] == "measured"
    assert node["unexplained"] == pytest.approx(-40.0, rel=1e-6)
    assert total(node) == pytest.approx(node["gap"], abs=1e-9)


def test_an_implied_exit_rate_absorbs_a_write_off_and_says_so(caplog):
    """Form R, implied: no residual by construction; the write-off is inside
    the exit rate, and the load-time check names the period."""
    with caplog.at_level(logging.WARNING, logger="breakdown.loading"):
        _, _, out = rca(FORM_R, world(writeoff=200))
    node = out["nodes"]["open_deals"]
    assert node["unexplained"] == 0.0 and node["unexplained_status"] == "definitional"
    rate = next(c for c in node["contributions"] if c["path"] == "exit_rate")
    assert rate["estimate"] < 0
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "not a proportion" in said and acc_week(ACC_STALL[0]) in said


# --- The planted mechanisms rank first ------------------------------------


def test_a_stall_ranks_the_exit_rate_first_under_form_r():
    _, _, out = rca(FORM_R, world(stall=1.6))
    node = out["nodes"]["open_deals"]
    shares = {c["parent"]: c["share_of_gap"] for c in node["contributions"]}
    assert shares["deal_exit_rate"] > 0.9
    rate = next(c for c in node["contributions"] if c["parent"] == "deal_exit_rate")
    assert rate["ci_95"][0] > 0
    assert out["ranked_causes"][0]["metric"] == "deal_exit_rate"


def test_the_exit_rate_outranks_the_stock_it_drains():
    """The coordinator's finding from the fake_companies phase-0 runs: a node's
    score includes everything its parents explain, so an ancestor never
    outscored its child and the stock ranked above its own cause. The stock is
    ranked on what its paths leave to it."""
    _, _, out = rca(
        FORM_R + VALUE_CHILD, world(stall=1.6), target="pipeline_value", **acc_windows()
    )
    order = [r["metric"] for r in out["ranked_causes"]]
    assert order[0] == "deal_exit_rate"
    assert order.index("deal_exit_rate") < order.index("open_deals")
    scores = {r["metric"]: r["score"] for r in out["ranked_causes"]}
    assert scores["open_deals"] < 0.1


def test_a_surge_ranks_the_inflow_first():
    _, _, out = rca(FORM_R, world(surge=1.4))
    node = out["nodes"]["open_deals"]
    leads = next(c for c in node["contributions"] if c["parent"] == "leads")
    assert leads["share_of_gap"] > 0.9
    assert out["ranked_causes"][0]["metric"] == "leads"


def test_form_f_credits_an_outflow_that_only_reacted_to_a_bigger_stock():
    """The documented cost of Form F (`docs/model.md`): more arrivals mean
    more exits a week later, and the outflow path is credited with them, in
    the opposite direction. Form R reads the same world as the inflow alone,
    because the exits that scale with the stock are inside `h · S[t-1]`."""
    _, _, out = rca(FORM_F, world(surge=1.4))
    node = out["nodes"]["open_deals"]
    est = {c["parent"]: c["estimate"] for c in node["contributions"]}
    assert est["leads"] > node["gap"] > 0 > est["closed_deals"]


def test_form_f_names_the_outflow_for_a_stall():
    _, _, out = rca(FORM_F, world(stall=1.6))
    assert out["ranked_causes"][0]["metric"] == "closed_deals"


def test_momentum_is_a_component_and_never_ranked():
    _, _, out = rca(FORM_R, world())
    node = out["nodes"]["open_deals"]
    assert set(node["components"]) == {"momentum"}
    assert "open_deals" not in [r["metric"] for r in out["ranked_causes"]]
    assert not any(c["parent"] == "momentum" for c in node["contributions"])


def test_a_growing_stock_has_momentum_with_nothing_changed():
    """Design §3.1: constant net flow N gives a gap of N(m+n)/2 that is no
    path's fault."""
    dates = pd.date_range("2024-01-01", periods=30, freq="7D")
    inflow = np.full(30, 20.0) + np.random.default_rng(1).normal(0, 0.5, 30)
    outflow = np.full(30, 15.0)
    level = 100 + np.cumsum(inflow - outflow)
    frame = pd.DataFrame(
        {"date": dates, "leads": inflow, "closed_deals": outflow, "open_deals": level}
    )
    _, _, out = rca(
        tree("{inflows: [leads], outflows: [closed_deals]}").replace(FLOWS, FLOWS[:120]),
        frame,
        **acc_windows(ref=(10, 18), an=(18, 24)),
    )
    node = out["nodes"]["open_deals"]
    net = float((inflow - outflow)[10:18].mean())
    assert node["components"]["momentum"]["estimate"] == pytest.approx(net * (8 + 6) / 2)


# --- The derived exit rate ------------------------------------------------


def test_the_exit_rate_is_a_parentless_rate_over_the_opening_stock():
    parser, data, _ = rca(FORM_R_OUT, world(stall=1.6))
    defn = parser.dag.nodes["deal_exit_rate"]["definition"]
    assert defn.kind == "rate" and defn.derived and defn.exit_rate_of == "open_deals"
    assert list(parser.dag.predecessors("deal_exit_rate")) == []
    frame = world(stall=1.6).set_index("date")
    lo, hi = pd.Timestamp(acc_week(40)), pd.Timestamp(acc_week(45))
    opening = frame["open_deals"].shift(1).loc[lo:hi]
    expected = frame["closed_deals"].loc[lo:hi].sum() / opening.sum()
    assert node_window_value(data, "deal_exit_rate", lo, hi) == pytest.approx(expected)
    # The first loaded week has no opening stock: undefined, never filled.
    assert np.isnan(data.series("deal_exit_rate")["deal_exit_rate"].iloc[0])


def test_implied_and_outflow_exit_rates_agree_when_the_identity_closes():
    _, implied, _ = rca(FORM_R, world(stall=1.6))
    _, declared, _ = rca(FORM_R_OUT, world(stall=1.6))
    a = implied.series("deal_exit_rate")["deal_exit_rate"].to_numpy()[1:]
    b = declared.series("deal_exit_rate")["deal_exit_rate"].to_numpy()[1:]
    assert np.allclose(a, b)


def test_a_stall_moves_the_equilibrium_by_littles_law():
    _, _, out = rca(FORM_R, world(stall=1.6))
    eq = out["nodes"]["open_deals"]["accumulation"]["equilibrium"]
    for window in ("reference", "analysis"):
        assert eq[window]["level"] > 0
        assert eq[window]["e_folding_periods"] == pytest.approx(
            -1 / np.log1p(-eq[window]["exit_rate"])
        )
    assert eq["analysis"]["level"] / eq["reference"]["level"] > 1.4
    assert eq["analysis"]["exit_rate"] < eq["reference"]["exit_rate"]


def test_e_folding_is_undefined_where_there_is_no_relaxation():
    assert e_folding_periods(0.0) is None and e_folding_periods(1.0) is None
    assert e_folding_periods(float("nan")) is None
    assert e_folding_periods(0.02) == pytest.approx(49.5, rel=0.01)


# --- What-if: Little's law, and refusing a stock with no steady state -------


BASELINE = {"baseline_start": acc_week(32), "baseline_end": "2024-09-29"}


def test_a_what_if_on_the_exit_rate_moves_the_stock_to_its_new_equilibrium():
    parser, data = load_world(FORM_R, world())
    sc = ScenarioRequest(
        **BASELINE,
        interventions=[{"metric": "deal_exit_rate", "mode": "pct", "value": -0.2}],
    )
    out = run_scenario(parser.dag, data, {}, sc)
    node = out["nodes"]["open_deals"]
    steady = node["steady_state"]
    assert steady["simulated"]["level"] == pytest.approx(steady["baseline"]["level"] / 0.8)
    assert node["delta"]["estimate"] == pytest.approx(
        steady["simulated"]["level"] - steady["baseline"]["level"]
    )
    assert steady["simulated"]["periods_to_95pct"] == pytest.approx(
        np.log(20) * steady["simulated"]["e_folding_periods"]
    )
    assert any(
        w["kind"] == "time_to_equilibrium" and w["metric"] == "open_deals" for w in out["warnings"]
    )
    json.dumps(out, allow_nan=False)


def test_a_what_if_through_a_form_f_stock_is_refused_by_name():
    parser, data = load_world(FORM_F, world())
    sc = ScenarioRequest(
        **BASELINE, interventions=[{"metric": "leads", "mode": "pct", "value": 0.1}]
    )
    with pytest.raises(ValueError, match="no steady state"):
        run_scenario(parser.dag, data, {}, sc)
    # Pinning the stock itself is a do-operator on a level, and fine.
    sc = ScenarioRequest(
        **BASELINE, interventions=[{"metric": "open_deals", "mode": "pct", "value": 0.1}]
    )
    run_scenario(parser.dag, data, {}, sc)


# --- Refusals ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text, match",
    [
        (tree("{inflows: [leads]}").replace("kind: stock", "kind: flow"), "Only a stock"),
        (tree("{inflows: [leads]}").replace("source: w.open_deals", "formula: leads"), "source"),
        (tree("{inflows: [leads]}", "    parents: [leads]\n"), "both `accumulates` and `parents`"),
        (tree("{inflows: [leads]}", "    lags: {leads: 1}\n"), "lags"),
        (tree("{inflows: [leads]}", "    priors: {leads: {distribution: Normal}}\n"), "priors"),
        (tree("{inflows: [leads]}", "    likelihood: negative_binomial\n"), "likelihood"),
        (
            tree("{inflows: [leads]}", "    interventions: [{name: x, date: 2024-03-04}]\n"),
            "interventions",
        ),
        (tree("{}"), "no `inflows` and no"),
        (tree("{outflows: [closed_deals], exit_rate: h}"), "with no `inflows`"),
        (tree("{inflows: [leads, leads]}"), "more than once"),
        (tree("{inflows: [leads], outflows: [leads]}"), "more than once"),
        (tree("{inflows: [leads], exit_rate: leads}"), "more than once"),
        (tree("{inflows: [open_deals]}"), "names itself"),
        (tree("{inflows: [leads], exit_rate: 2fast}"), "identifier"),
        (tree("{inflows: [leads], outflow: [closed_deals]}"), "Extra inputs"),
        (tree("{inflows: [leads], exit_rate: closed_deals}"), "already a metric"),
        (tree("{inflows: [ghost]}"), "ghost"),
        (tree("{inflows: [leads], outflows: [ghost], exit_rate: h}"), "not a metric"),
        (
            tree("{inflows: [leads], outflows: [open_twin]}")
            + "  - {name: open_twin, source: w.t, grain: week, kind: stock}\n",
            "must be a `kind: flow`",
        ),
        (
            FLOWS
            + "  - {name: monthly_out, source: w.m, grain: month}\n"
            + "  - name: open_deals\n    source: w.o\n    grain: week\n    kind: stock\n"
            + "    accumulates: {inflows: [leads], outflows: [monthly_out], exit_rate: h}\n",
            "formed per week",
        ),
        (
            tree("{inflows: [leads], exit_rate: h}")
            + "  - name: other\n    source: w.x\n    grain: week\n    kind: stock\n"
            + "    accumulates: {inflows: [leads], exit_rate: h}\n",
            "both name their exit rate",
        ),
        (FLOWS + "  - {name: h, grain: week, kind: rate, exit_rate_of: x}\n", "exit_rate_of"),
        ("provider: {type: none}\n" + FORM_R, "provider: none"),
    ],
)
def test_every_declaration_that_is_not_the_identity_is_refused(text, match):
    with pytest.raises(ValueError, match=match):
        Parser(text)


def test_more_paths_than_the_cap_are_refused_at_parse_and_in_the_engine():
    flows = [f"f{i}" for i in range(MAX_ACCUMULATION_PATHS + 1)]
    text = "metrics:\n" + "".join(f"  - {{name: {f}, source: w.{f}, grain: week}}\n" for f in flows)
    text += (
        "  - name: s\n    source: w.s\n    grain: week\n    kind: stock\n"
        f"    accumulates: {{inflows: [{', '.join(flows)}]}}\n"
    )
    with pytest.raises(ValueError, match=f"too many.*at most {MAX_ACCUMULATION_PATHS}"):
        Parser(text)
    with pytest.raises(ValueError, match="too many"):
        _accumulation_shapley(flows, lambda c: np.zeros(1))


def test_a_replay_with_no_opening_level_is_refused_for_the_target_and_degraded_below_it():
    frame = world()
    windows = acc_windows(ref=(0, 8), an=(8, 14))
    with pytest.raises(ValueError, match="no value there"):
        rca(FORM_F, frame, **windows)
    _, _, out = rca(FORM_F + VALUE_CHILD, frame, target="pipeline_value", **windows)
    node = out["nodes"]["open_deals"]
    assert node["status"] == "attribution_failed" and "one week later" in node["status_reason"]


def test_the_default_reference_window_leaves_room_for_the_opening_level():
    """The matched block before a six-week analysis would start on the first
    loaded week, whose opening level does not exist; the default starts one
    week later instead of handing `run_rca` a window it then refuses."""
    parser, data = load_world(FORM_R, world())
    out = run_rca(
        parser.dag,
        data,
        {},
        "open_deals",
        analysis_start=acc_week(6),
        analysis_end="2024-02-25",
        reference_sensitivity=False,
    )
    assert out["reference_window"]["start"] == acc_week(1)
    assert out["nodes"]["open_deals"]["status"] == "ok"
    with pytest.raises(ValueError, match="opening level"):
        run_rca(
            parser.dag,
            data,
            {},
            "open_deals",
            analysis_start=acc_week(1),
            analysis_end="2024-01-14",
            reference_sensitivity=False,
        )


def test_an_exit_rate_with_no_value_inside_the_span_is_refused_by_name():
    frame = world()
    frame.loc[35, "open_deals"] = 0.0  # opens week 36 empty: no exit rate there
    frame.loc[35:, "open_deals"] = 0.0
    frame.loc[35:, "leads"] = 0.0
    with pytest.raises(ValueError, match="opened the period empty"):
        rca(FORM_R, frame)


def test_an_implied_exit_rate_has_no_residual_to_fit():
    parser, data = load_world(FORM_R, world())
    with pytest.raises(ValueError, match="nothing to fit"):
        fit_metric(parser.dag, data, "open_deals", inference_method="advi")


# --- Load-time verification -------------------------------------------------


def test_an_identity_that_does_not_close_is_named_at_load(caplog):
    frame = world()
    frame["leads"] = frame["leads"] * 12  # cases, not units
    with caplog.at_level(logging.WARNING, logger="breakdown.loading"):
        load_world(FORM_F, frame)
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "departs from its accumulation identity" in said and "worst periods" in said


@pytest.mark.parametrize("text", [FORM_F, FORM_R_OUT], ids=["form_f", "form_r_outflows"])
def test_a_one_period_break_is_named_though_the_average_closes(text, caplog):
    # A week of closes that never reached the warehouse: the stock did fall,
    # the outflow says nothing left. Averaged over the window it is far under
    # the drift bar, which is how the mean alone missed Meridian's sync gap.
    frame = world()
    gross = float((frame["leads"].abs() + frame["closed_deals"].abs()).mean())
    week = len(frame) // 2
    frame.loc[week, "closed_deals"] -= 0.3 * gross
    with caplog.at_level(logging.WARNING, logger="breakdown.loading"):
        parser, data = load_world(text, frame)
    found = accumulation_identity_check(parser, data, "open_deals")
    assert found["drift"] <= IDENTITY_DRIFT and found["breaks"] >= 1
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "breaks from its accumulation identity" in said
    assert str(pd.Timestamp(frame.loc[week, "date"]).date()) in said


def test_a_closing_identity_is_not_warned_about(caplog):
    with caplog.at_level(logging.WARNING, logger="breakdown.loading"):
        load_world(FORM_F, world(stall=1.6))
        load_world(FORM_R_OUT, world(stall=1.6))
    assert not [r for r in caplog.records if "accumulation" in r.getMessage()]


def test_a_count_distinct_stock_is_accepted_and_said_not_to_close(tmp_path):
    (tmp_path / "data").mkdir()
    bind = "{relation: e, grain_key: id, time_column: d, agg: %s%s}"
    text = f"""
provider: {{type: duckdb, data_dir: {tmp_path / "data"}}}
metrics:
  - {{name: joins, source: w.j, grain: week, bind: {bind % ("count", ", measure: id")}}}
  - name: members
    source: w.m
    grain: week
    kind: stock
    bind: {bind % ("count_distinct", ", measure: id, entity_key: id")}
    accumulates: {{inflows: [joins], exit_rate: churn}}
"""
    found = stock_period_problems(Parser(text).config)
    assert found.refusals == []
    assert len(found.accumulation_mismatches) == 1
    line = found.accumulation_mismatches[0]
    assert "'members'" in line and "not the level at its end" in line and "'churn'" in line


# --- Rule 3 -----------------------------------------------------------------


@pytest.mark.parametrize("text", [FORM_F, FORM_R, FORM_R_OUT])
def test_every_accumulation_payload_encodes_strictly(text):
    _, _, out = rca(text + VALUE_CHILD, world(stall=1.6), target="pipeline_value")
    json.dumps(out, allow_nan=False)
    # A one-period reference withholds every interval by name.
    _, _, out = rca(text, world(stall=1.6), **acc_windows(ref=(39, 40), an=(40, 46)))
    node = out["nodes"]["open_deals"]
    assert node["ci_status"] == "degenerate_single_period"
    assert all(c["ci_95"] is None for c in node["contributions"])
    assert node["components"]["momentum"]["ci_95"] is None
    json.dumps(out, allow_nan=False)


def test_the_replay_gap_matches_the_window_means_of_the_replayed_path():
    rng = np.random.default_rng(0)
    inflow = rng.normal(20, 1, (1, 14))
    rate = np.full((1, 14), 0.2)
    weights = np.r_[np.full(8, -1 / 8), np.full(6, 1 / 6)]
    level, path = 80.0, []
    for t in range(14):
        level = level * (1 - rate[0, t]) + inflow[0, t]
        path.append(level)
    path = np.array(path)
    expected = path[8:].mean() - path[:8].mean()
    assert _replay_gap(80.0, inflow, rate, "rate", weights)[0] == pytest.approx(expected)
    out = np.full((1, 14), 18.0)
    flows = 80.0 + np.cumsum(inflow[0] - out[0])
    expected = flows[8:].mean() - flows[:8].mean()
    assert _replay_gap(80.0, inflow, out, "flows", weights)[0] == pytest.approx(expected)


@pytest.mark.slow
def test_a_form_f_stock_fits_its_identity_residual():
    """The residual fit (`model._accumulation_residual_frame`): a formula-
    residual fit with the previous level as a column, so the fit is of what
    the flows did not put there."""
    parser, data = load_world(FORM_F, world(writeoff=40))
    fit = fit_metric(parser.dag, data, "open_deals", inference_method="advi", random_seed=0)
    assert fit.parents == []
    assert fit.diagnostics.get("fitted_quantity") in (None, "formula_residual")
    assert fit.y_std > 0


# --- MCP shaping ------------------------------------------------------------


def test_mcp_keeps_the_replay_and_says_how_to_read_it_only_where_it_applies():
    from breakdown.mcp.shaping import (
        RCA_HOW_TO_READ,
        WHATIF_HOW_TO_READ,
        compact_rca,
        rca_how_to_read,
        round_floats,
        whatif_how_to_read,
    )

    _, _, out = rca(FORM_R + VALUE_CHILD, world(stall=1.6), target="pipeline_value")
    compact = round_floats(compact_rca(out))
    node = compact["nodes"]["open_deals"]
    assert node["accumulation"]["form"] == "rate" and "baselines" not in node["accumulation"]
    assert {c["parent"]: c["path"] for c in node["contributions"]} == {
        "leads": "inflow",
        "deal_exit_rate": "exit_rate",
    }
    assert "momentum" in node["components"]
    assert "path" not in compact["nodes"]["pipeline_value"]["contributions"][0]
    guide = rca_how_to_read(out)
    assert "`open_deals` is an identity of its flows" in guide
    assert "zero by construction" in guide
    json.dumps(compact, allow_nan=False)
    # Absent the field, the guide is the static one.
    _, _, plain = rca(FORM_F, world(), target="leads")
    assert rca_how_to_read(plain) == RCA_HOW_TO_READ

    parser, data = load_world(FORM_R, world())
    sc = ScenarioRequest(
        **BASELINE, interventions=[{"metric": "leads", "mode": "pct", "value": 0.1}]
    )
    result = run_scenario(parser.dag, data, {}, sc)
    assert "`open_deals` accumulates its flows" in whatif_how_to_read("fitted", result)
    assert whatif_how_to_read("fitted") == WHATIF_HOW_TO_READ
