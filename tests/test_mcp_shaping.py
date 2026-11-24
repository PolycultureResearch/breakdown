"""Unit tests for MCP response shaping: rounding, compaction, deep links."""

from urllib.parse import quote

from breakdown.mcp.shaping import (
    COLD_START_HOW_TO_READ,
    RCA_HOW_TO_READ,
    SLICE_HOW_TO_READ,
    WHATIF_HOW_TO_READ,
    compact_rca,
    compact_scenario,
    compact_slice,
    metric_link,
    rca_how_to_read,
    rca_link,
    round_floats,
    whatif_how_to_read,
    whatif_link,
)


def test_round_floats():
    assert round_floats(0.123456789) == 0.1235
    assert round_floats(123456.789) == 123500.0
    assert round_floats(-0.000123456) == -0.0001235
    assert round_floats(0.0) == 0.0
    assert round_floats(7) == 7  # ints untouched
    assert round_floats(float("nan")) is None
    assert round_floats(float("inf")) is None
    assert round_floats({"a": [1.23456, {"b": 9.87654}]}) == {"a": [1.235, {"b": 9.877}]}


def test_links_match_ui_deep_link_params():
    # Param names are applyDeepLink()'s contract in static/app.js — renaming
    # them there must break this test.
    url = rca_link("revenue", "2024-01-01", "2024-02-15", "2024-02-16", "2024-04-09")
    assert url == (
        "http://127.0.0.1:9090/ui/#rca=revenue"
        "&reference_start=2024-01-01&reference_end=2024-02-15"
        "&analysis_start=2024-02-16&analysis_end=2024-04-09"
    )
    assert metric_link("order_count") == "http://127.0.0.1:9090/ui/#metric=order_count"

    scenario = {"baseline_start": "2024-03-01", "baseline_end": "2024-04-09"}
    url = whatif_link(scenario)
    assert url.startswith("http://127.0.0.1:9090/ui/#whatif=")
    assert quote('{"baseline_start":"2024-03-01"') in url


def test_links_respect_public_url_env(monkeypatch):
    monkeypatch.setenv("BREAKDOWN_PUBLIC_URL", "https://breakdown.example.com/")
    assert metric_link("revenue") == "https://breakdown.example.com/ui/#metric=revenue"
    monkeypatch.delenv("BREAKDOWN_PUBLIC_URL")
    monkeypatch.setenv("BREAKDOWN_PORT", "8123")
    assert metric_link("revenue") == "http://127.0.0.1:8123/ui/#metric=revenue"


def _rca_fixture():
    contribution = {
        "parent": "order_count",
        "estimate": -160000.0,
        "share_of_gap": 1.398,
        "ci_95": [-200800.0, -119800.0],
        "prob_same_direction": 1.0,
        "decomposition": {
            "means": {"estimate": -1.0, "ci_95": [-2.0, 0.0]},
            "comovement": {"estimate": 0.1, "ci_95": [-0.1, 0.2]},
        },
    }
    ok_node = {
        "status": "ok",
        "grain": "day",
        "effective_windows": {
            "reference": {"start": "2024-01-01", "end": "2024-02-15", "n_periods": 46},
            "analysis": {"start": "2024-02-16", "end": "2024-04-09", "n_periods": 54},
        },
        "baseline": 860600.0,
        "actual": 746200.0,
        "gap": -114400.0,
        "relative_change": -0.133,
        "attribution_method": "shapley",
        "inference_method": None,
        "fit_quality": None,
        "sign_warnings": None,
        "fit_window": None,
        "seasonality_warnings": None,
        "ci_status": "ok",
        "unexplained": 3608.0,
        "components": {
            "trend": {"estimate": -0.13, "ci_95": [-0.2, -0.05]},
            "seasonal": {"estimate": 0.0, "ci_95": [-0.01, 0.01]},
        },
        "interaction": {"estimate": -742.3, "ci_95": [-2447.0, 961.8]},
        "contributions": [contribution],
    }
    skipped_node = {
        "status": "window_shorter_than_grain",
        "grain": "month",
        "effective_windows": None,
        "baseline": None,
        "actual": None,
        "gap": None,
        "relative_change": None,
        "attribution_method": None,
        "fit_quality": None,
        "sign_warnings": None,
        "ci_status": None,
        "unexplained": None,
        "components": None,
        "interaction": None,
        "contributions": [],
    }
    return {
        "target": "revenue",
        "reference_window": {"start": "2024-01-01", "end": "2024-02-15"},
        "analysis_window": {"start": "2024-02-16", "end": "2024-04-09"},
        "reference_defaulted": False,
        "reference_sensitivity": {
            "status": "stable",
            "top_cause": "m0",
            "top_cause_stable": True,
            "gap_sign_stable": True,
            "gap_range": [-8200.0, -8000.0],
            "reason": None,
            "alternatives": [
                {
                    "shift": "one_period_earlier",
                    "label": "one week earlier",
                    "reference_window": {"start": "2023-12-25", "end": "2024-02-08"},
                    "status": "ok",
                    "reason": None,
                    "gap": -8200.0,
                    "top_cause": "m0",
                    "note": None,
                },
                {
                    "shift": "one_block_earlier",
                    "label": "one whole block earlier",
                    "reference_window": None,
                    "status": "unavailable",
                    "reason": "no loaded history before 2024-01-01 for a block one whole block earlier",
                    "gap": None,
                    "top_cause": None,
                    "note": None,
                },
            ],
        },
        "nodes": {"revenue": ok_node, "monthly_costs": skipped_node},
        "ranked_causes": [
            {"metric": f"m{i}", "score": 1.0 - i / 20, "via": "revenue"} for i in range(15)
        ],
    }


def test_compact_rca():
    out = compact_rca(_rca_fixture())

    assert set(out) == {
        "target",
        "reference_window",
        "analysis_window",
        "reference_defaulted",
        "reference_sensitivity",
        "nodes",
        "ranked_causes",
    }
    assert out["reference_defaulted"] is False
    assert len(out["ranked_causes"]) == 10  # capped

    node = out["nodes"]["revenue"]
    # windows collapse to period counts; components keep their uncertainty —
    # a trend estimate without its interval would reach the narrator as model
    # structure stated with certainty the model never claimed (C9)
    assert node["n_periods"] == {"reference": 46, "analysis": 54}
    assert node["components"] == {
        "trend": {"estimate": -0.13, "ci_95": [-0.2, -0.05]},
        "seasonal": {"estimate": 0.0, "ci_95": [-0.01, 0.01]},
    }
    # `interaction` must never reappear here (C9): each contribution's
    # `estimate` already contains its co-movement part, and with the
    # per-contribution `decomposition` dropped there is nothing in the payload
    # to say so — an agent that summed the contributions and added
    # `interaction` would double-count the entire co-movement term.
    assert "interaction" not in node
    # null node fields are omitted, not serialized
    assert "fit_quality" not in node and "sign_warnings" not in node
    assert "fit_periods" not in node and "seasonality_warnings" not in node
    # contributions keep the narration channels and drop the decomposition
    contrib = node["contributions"][0]
    assert set(contrib) == {"parent", "estimate", "share_of_gap", "ci_95", "prob_same_direction"}

    # skipped nodes shrink to their status instead of a null skeleton
    assert out["nodes"]["monthly_costs"] == {
        "status": "window_shorter_than_grain",
        "grain": "month",
    }


def test_compact_rca_keeps_the_reason_and_gap_of_a_node_that_could_not_be_analyzed():
    """`fit_failed` / `attribution_failed` are not `window_shorter_than_grain`.

    Both carry a `status_reason` naming the offending parent and dates, and an
    `attribution_failed` node measured a real gap off the data — only the split
    is missing. Compacting those away leaves an assistant a bare label it can
    only narrate as "nothing happened here", which is the one reading the
    status exists to prevent.
    """
    fixture = _rca_fixture()
    fixture["nodes"]["aov"] = {
        "status": "attribution_failed",
        "grain": "day",
        "status_reason": "parent 'order_count' is zero on 1 of 14 analysis-window day(s) (2024-04-01).",
        "effective_windows": None,
        "baseline": 184.7,
        "actual": 182.2,
        "gap": -2.5,
        "relative_change": -0.0135,
        "attribution_method": None,
        "fit_quality": None,
        "sign_warnings": None,
        "ci_status": None,
        "unexplained": None,
        "components": None,
        "interaction": None,
        "contributions": [],
    }

    node = compact_rca(fixture)["nodes"]["aov"]

    assert node["status"] == "attribution_failed"
    assert "order_count" in node["status_reason"] and "2024-04-01" in node["status_reason"]
    assert node["gap"] == -2.5  # the movement is measured; only the split is not
    assert node["baseline"] == 184.7 and node["actual"] == 182.2
    # still compact: none of the ok-node analysis channels are invented for it
    assert "contributions" not in node and "unexplained" not in node

    # the caveat that travels with the payload has to say what these mean
    assert "not analyzed" in RCA_HOW_TO_READ
    assert "ranked_causes` is incomplete" in RCA_HOW_TO_READ


def test_compact_rca_surfaces_fit_window_and_seasonality_warnings():
    """Posterior nodes carry the fit-window length (the training data is all
    loaded history, not the reference window) and any seasonality
    identifiability warnings — both decision-relevant for the caller."""
    fixture = _rca_fixture()
    node = fixture["nodes"]["revenue"]
    node["attribution_method"] = "posterior"
    node["fit_window"] = {"start": "2024-01-01", "end": "2024-02-15", "n_periods": 46}
    node["seasonality_warnings"] = ["seasonality 'weekly' (period 7) needs >= 14 periods"]

    out = compact_rca(fixture)

    compact = out["nodes"]["revenue"]
    assert compact["fit_periods"] == 46
    assert "start" not in compact  # start/end dropped for token economy
    assert compact["seasonality_warnings"] == node["seasonality_warnings"]


def test_compact_rca_keeps_withheld_ci():
    fixture = _rca_fixture()
    contrib = fixture["nodes"]["revenue"]["contributions"][0]
    contrib["ci_95"] = None  # degenerate window: interval honestly withheld
    fixture["nodes"]["revenue"]["ci_status"] = "degenerate_single_period"
    fixture["nodes"]["revenue"]["components"]["trend"]["ci_95"] = None
    out = compact_rca(fixture)
    # ci_95: null is meaningful (see how_to_read) and must survive compaction —
    # in contributions and in components alike
    assert out["nodes"]["revenue"]["contributions"][0]["ci_95"] is None
    assert out["nodes"]["revenue"]["components"]["trend"] == {"estimate": -0.13, "ci_95": None}
    assert out["nodes"]["revenue"]["ci_status"] == "degenerate_single_period"


def test_compact_scenario():
    fixture = {
        "mode": "fitted",
        "baseline_window": {"start": "2024-03-01", "end": "2024-04-09"},
        "n_draws": 2000,
        "seed": 0,
        "sources": [
            {"id": "i:daily_sessions", "kind": "intervention", "label": "daily_sessions +15.0%"}
        ],
        "nodes": {
            "daily_sessions": {
                "status": "intervened",
                "baseline": 1446.0,
                "simulated": 1663.0,
                "delta": {"estimate": 216.9, "ci_95": [216.9, 216.9]},
                "relative_delta": 0.15,
                "prob_direction": 1.0,
                "fit_quality": None,
                "extrapolation": {
                    "flag": True,
                    "hist_min": 1.0,
                    "hist_max": 2.0,
                    "hist_mean": 1.5,
                    "hist_std": 0.2,
                },
                "non_physical": True,
                "contributions": [{"source": "i:daily_sessions", "estimate": 216.9}],
            },
            "average_order_value": {
                "status": "baseline",
                "baseline": 508.0,
                "simulated": 508.0,
                "delta": {"estimate": 0.0, "ci_95": [0.0, 0.0]},
                "relative_delta": 0.0,
                "prob_direction": None,
                "fit_quality": None,
                "extrapolation": {
                    "flag": False,
                    "hist_min": 1.0,
                    "hist_max": 2.0,
                    "hist_mean": 1.5,
                    "hist_std": 0.2,
                },
                "non_physical": False,
                "contributions": [],
            },
        },
        "warnings": [
            {"kind": "extrapolation", "metric": "daily_sessions", "detail": "…"},
            {"kind": "non_physical", "metric": "daily_sessions", "detail": "…"},
        ],
        "caveats": ["local slopes", "confounders", "asserted assumptions"],
    }
    out = compact_scenario(fixture)

    # mode passes through so a client can label the result
    assert out["mode"] == "fitted"
    # extrapolation stats collapse to the flag; detail lives in warnings
    assert out["nodes"]["daily_sessions"]["extrapolation"] is True
    # ...and the stronger verdict travels beside it, or an agent holding only
    # `extrapolation: true` cannot tell "unprecedented" from "impossible" (C26)
    assert out["nodes"]["daily_sessions"]["non_physical"] is True
    # unaffected nodes shrink to their baseline
    assert out["nodes"]["average_order_value"] == {"status": "baseline", "baseline": 508.0}
    # caveats and warnings pass through verbatim
    assert out["warnings"] == fixture["warnings"]
    assert out["caveats"] == fixture["caveats"]


def test_how_to_read_guides():
    for guide in (RCA_HOW_TO_READ, SLICE_HOW_TO_READ, WHATIF_HOW_TO_READ):
        assert guide.startswith("How to read")
        # Substantial but token-bounded. Raised from 2500 to 2800 for
        # roadmap 1.11's `unexplained_status` line: the guide was 9 characters
        # under the old ceiling, and this is the one distinction an agent
        # cannot reconstruct from the payload — read wrong, it narrates a
        # verified identity that was never verified. Raise it again only for
        # something with that shape.
        #
        # Raised to 3200 for `window_aggregate`, which is that shape twice
        # over. Without it an agent reading a rate's window value cannot know
        # whether it is Σnumerator / Σdenominator or the mean of the ratios,
        # and cannot tell a metric that has no denominator *by nature* from a
        # tree nobody has finished configuring — so its remedy for a median
        # would be "declare a denominator", advice that cannot be followed.
        #
        # Raised to 4000 for `khat_status` (roadmap S2), which is that shape a
        # third time and is the only entry here that changes whether a `ci_95`
        # should be quoted at all. Its `unusable` value marks an interval that
        # is not evidence about the real one, which an agent seeing the bare
        # enum would read as a quibble. It also has to say what the *absence*
        # of the field means: since NUTS became the default, most nodes carry
        # no `khat_status`, and "no verdict" and "clean" are the same silence
        # unless the guide separates them. The what-if guide carries the short
        # form of the same thing.
        #
        # Raised to 4400 for `khat_se` / `khat_borderline` (roadmap S22),
        # which is that shape a fourth time and is the *only* entry that
        # qualifies another entry: an agent holding `khat_status: "ok"` with
        # no way to know the estimate could not separate `ok` from `suspect`
        # narrates the intervals as sound, which is the exact failure
        # `khat_status` was added to prevent. The band is a coin flip more
        # often than the bare enum suggests — k̂'s standard error is around
        # 0.15, against a `suspect` band 0.2 wide.
        #
        # Raised again to 5000 for `collinearity_status` (roadmap S4) — a
        # fifth entry, and the only one that changes what an agent may do with
        # the *ranking* of a node's parents. A collinear pair arrives as two
        # contributions with two different point estimates and nothing marking
        # them as one quantity read twice, so a narrator with the bare enum
        # ranks them, which is precisely the number the data does not
        # determine and the way this engine's output most easily becomes a
        # wrong decision.
        #
        # Raised to 5400 for `ppc_status` (roadmap S3) — a sixth entry, and the
        # only one that tells an agent *what kind* of thing went wrong with a
        # fit. `fit_quality: "suspect"` is a single bit covering two failures
        # that want opposite responses: a sampler that struggled (re-run it,
        # lengthen the chains) and a model that is wrong for the data (no
        # re-run helps; the node needs a different likelihood or a different
        # definition). Since S3, a NUTS fit can be `suspect` for the second
        # reason — and an agent holding the bare bit would recommend the first,
        # confidently, forever. The entry also has to say what its absence
        # means, for the reason `khat_status` does.
        #
        # Raised to 5800 for the windows rule (issue #114) — the one instruction
        # that decides whether anything the agent narrates can be re-run — and
        # to 6500 once the C32 `rollup` clause and the S23
        # `reference_sensitivity` entry landed the same day (6,225 together):
        # without the S23 entry an agent reads `unstable` as a fault and
        # `gap_range` as an interval, the second being the misreading the
        # field exists to prevent. Each clause was checked against the others
        # for overlap before the ceiling moved.
        #
        # Raised to 6600 for the S24 `interventions` clause (6,544): a declared
        # step is a term in the gap that is neither a parent nor model
        # structure, and an agent without the clause files it under one or
        # the other — as a cause to drill into, or as nobody's fault. The two
        # readings that change what may be *said* about one (`claim`,
        # `indicator_unchanged`) are per-node addenda in `rca_how_to_read`,
        # not here.
        #
        # Raised to 6900 for the intervention-interval sentence (grill
        # 2026-10-05 L8/L13): an intervention's `ci_95` is the coefficient's
        # posterior alone, with no window resampling in it, and the guide's
        # one general line about `ci_95` let an agent read it beside a
        # contribution's as the same kind of interval.
        assert 400 < len(guide) < 6900
    assert "unexplained" in RCA_HOW_TO_READ
    # Issue #114: both windows travel in the payload, and the guide has to say
    # they are what every figure is a contrast of — and to quote them.
    assert "`reference_window`" in RCA_HOW_TO_READ and "`analysis_window`" in RCA_HOW_TO_READ
    assert "`reference_defaulted`" in RCA_HOW_TO_READ
    assert "window_aggregate" in RCA_HOW_TO_READ
    assert "collinearity_status" in RCA_HOW_TO_READ
    assert "ppc_status" in RCA_HOW_TO_READ and "ppc_status" in WHATIF_HOW_TO_READ
    assert "khat_status" in RCA_HOW_TO_READ and "khat_status" in WHATIF_HOW_TO_READ
    assert "prob_direction" in WHATIF_HOW_TO_READ
    # C9: contributions sum to the *point* delta (`delta.estimate`), and the
    # guide must not claim they sum to "the delta" as if it covered the
    # posterior too.
    assert "delta.estimate" in WHATIF_HOW_TO_READ
    assert "sum to the node's delta estimate" not in WHATIF_HOW_TO_READ
    assert "excess" in SLICE_HOW_TO_READ
    assert "reconciliation" in SLICE_HOW_TO_READ


def test_compact_scenario_cold_start_keeps_belief_intervals():
    fixture = {
        "mode": "cold_start",
        "baseline_window": None,
        "n_draws": 2000,
        "seed": 0,
        "sources": [{"id": "i:sessions", "kind": "intervention", "label": "sessions +10.0%"}],
        "nodes": {
            "sessions": {
                "status": "intervened",
                "baseline": 1200.0,
                "baseline_ci_95": [830.0, 1570.0],
                "simulated": 1320.0,
                "delta": {"estimate": 120.0, "ci_95": [83.0, 157.0]},
                "relative_delta": 0.10,
                "prob_direction": 1.0,
                "fit_quality": None,
                "extrapolation": {"flag": False, "plausible_min": 0.0, "plausible_max": None},
                "non_physical": False,
                "contributions": [{"source": "i:sessions", "estimate": 120.0}],
            },
            "aov": {
                # point-asserted baseline: no belief interval to report
                "status": "baseline",
                "baseline": 50.0,
                "baseline_ci_95": None,
                "simulated": 50.0,
                "delta": {"estimate": 0.0, "ci_95": [0.0, 0.0]},
                "relative_delta": 0.0,
                "prob_direction": None,
                "fit_quality": None,
                "extrapolation": {"flag": False, "plausible_min": None, "plausible_max": None},
                "non_physical": False,
                "contributions": [],
            },
        },
        "warnings": [],
        "caveats": ["stated beliefs"],
    }
    out = compact_scenario(fixture)

    assert out["mode"] == "cold_start"
    assert out["baseline_window"] is None
    # the belief interval around an uncertain operating point survives compaction
    assert out["nodes"]["sessions"]["baseline_ci_95"] == [830.0, 1570.0]
    # a point baseline stays compact: null interval is omitted, not emitted
    assert out["nodes"]["aov"] == {"status": "baseline", "baseline": 50.0}


def test_whatif_how_to_read_modes():
    assert whatif_how_to_read("fitted") == WHATIF_HOW_TO_READ
    cold = whatif_how_to_read("cold_start")
    assert cold.startswith(WHATIF_HOW_TO_READ)
    assert COLD_START_HOW_TO_READ in cold
    assert "COLD START" in cold
    assert "never as evidence" in cold


def test_compact_slice():
    result = {
        "metric": "signups",
        "dimension": "region",
        "dimension_source": "customer__region",
        "grain": "day",
        "kind": "flow",
        "effective_windows": {
            "reference": {"start": "2024-02-05", "end": "2024-03-03", "n_periods": 28},
            "analysis": {"start": "2024-03-04", "end": "2024-03-10", "n_periods": 7},
        },
        "baseline": 1000.0,
        "actual": 900.0,
        "gap": -100.0,
        "attribution_method": "slice_sum",
        "mix_total": None,
        "slices": [
            {
                "value": "emea",
                "baseline": 220.0,
                "actual": 140.0,
                "contribution": -80.0,
                "share_of_gap": 0.8,
                "baseline_share": 0.22,
                "excess": -58.0,
                "ci_95": [-70.0, -45.0],
                "prob_concentrated": 0.99,
                "noise_level": False,
            },
            {
                "value": "__other__",
                "baseline": 780.0,
                "actual": 760.0,
                "contribution": -20.0,
                "share_of_gap": 0.2,
                "baseline_share": 0.78,
                "excess": 58.0,
                "ci_95": None,
                "prob_concentrated": None,
                "noise_level": None,
                "n_values": 5,
            },
        ],
        "reconciliation": {
            "mean_residual": 0.1,
            "max_abs_residual": 0.4,
            "residual_share_of_baseline": 0.0001,
            "status": "ok",
        },
        "ci_status": "ok",
        "caveats": [],
    }
    out = compact_slice(result)
    # window detail collapses to period counts
    assert out["n_periods"] == {"reference": 28, "analysis": 7}
    assert "effective_windows" not in out
    # nulls trimmed: empty caveats and the flow's mix_total disappear; the
    # __other__ row keeps only its populated fields (plus n_values)
    assert "caveats" not in out and "mix_total" not in out
    other = next(s for s in out["slices"] if s["value"] == "__other__")
    assert "ci_95" not in other and other["n_values"] == 5
    # meaningful falsy values survive the trim
    emea = next(s for s in out["slices"] if s["value"] == "emea")
    assert emea["noise_level"] is False
    assert out["reconciliation"] == {
        "status": "ok",
        "residual_share_of_baseline": 0.0001,
    }


def test_compact_rca_passes_lag_windows_through():
    """A lagged contribution's `lag`/`parent_windows` survive compaction —
    they are the dates a narrator (or a follow-up slice_metric call) needs —
    while unlagged contributions gain no keys."""
    fixture = _rca_fixture()
    contribs = fixture["nodes"]["revenue"]["contributions"]
    windows = {
        "reference": {"start": "2024-01-08", "end": "2024-02-06"},
        "analysis": {"start": "2024-03-01", "end": "2024-03-30"},
    }
    contribs[0]["lag"] = 3
    contribs[0]["parent_windows"] = windows

    out = compact_rca(fixture)
    lagged = out["nodes"]["revenue"]["contributions"][0]
    assert lagged["lag"] == 3
    assert lagged["parent_windows"] == windows
    for c in out["nodes"]["revenue"]["contributions"][1:]:
        assert "lag" not in c and "parent_windows" not in c


def test_compact_slice_carries_the_verdict_and_the_38_trio():
    """C24 + the 3.8 payload: `localized` (False included — a verdict, not a
    null), the threshold, `additivity`, `overlap` and `entity_flows` all
    survive compaction. Dropping them was the C9 failure mode through a new
    door: the agent surface lost exactly the fields that prevent the likeliest
    misreading (naming an unlocalized top slice; narrating a migration as two
    offsetting causes)."""
    result = {
        "metric": "active_users",
        "dimension": "platform",
        "dimension_source": "user__platform",
        "grain": "day",
        "kind": "stock",
        "effective_windows": {
            "reference": {"start": "2024-02-05", "end": "2024-03-03", "n_periods": 28},
            "analysis": {"start": "2024-03-04", "end": "2024-03-10", "n_periods": 7},
        },
        "baseline": 2069.0,
        "actual": 2050.0,
        "gap": -19.0,
        "attribution_method": "slice_sum",
        "mix_total": None,
        "localized": False,
        "localization": "not_localized",
        "localization_threshold": 0.25,
        "additivity": "overlapping",
        "overlap": {"mean": 37.0, "share_of_baseline": 0.018},
        "entity_flows": {
            "totals": {"new": 12, "churned": 31, "retained": 2026, "migrated": 36},
            "migrations": [{"from": "ios", "to": "web", "entities": 36}],
            "migration_net": 0,
            "reconciles_to_gap": False,
        },
        "slices": [
            {
                "value": "ios",
                "baseline": 900.0,
                "actual": 880.0,
                "contribution": -20.0,
                "share_of_gap": None,
                "baseline_share": 0.43,
                "excess": -11.0,
                "ci_95": None,
                "prob_concentrated": 0.6,
                "noise_level": True,
            }
        ],
        "reconciliation": {"status": "not_applicable", "residual_share_of_baseline": 0.018},
        "ci_status": "ok",
        "caveats": [],
    }
    out = compact_slice(result)
    assert out["localized"] is False
    assert out["localization"] == "not_localized"
    assert out["localization_threshold"] == 0.25
    # Roadmap 2.21's third state travels too, and the boolean beside it stays
    # `False` — an agent that knows only the boolean must not name `__other__`.
    tail = compact_slice(
        {**result, "localization": "long_tail", "localization_remedy": "Raise top_k."}
    )
    assert tail["localization"] == "long_tail" and tail["localized"] is False
    assert tail["localization_remedy"] == "Raise top_k."
    # Absent on the other two states, and trimmed rather than sent as a null.
    assert "localization_remedy" not in out
    assert out["additivity"] == "overlapping"
    assert out["overlap"]["share_of_baseline"] == 0.018
    assert out["entity_flows"]["migrations"][0]["from"] == "ios"
    # `unknown` additivity is background, not a finding, and is trimmed.
    plain = compact_slice({**result, "additivity": "unknown", "overlap": None})
    assert "additivity" not in plain and "overlap" not in plain


def test_compact_rca_carries_dropped_parents_and_the_guide_names_them():
    """Issue #113. A parent the fit left out is absent from `contributions`,
    which on its own reads as "contributed nothing". The record that says
    "was not fitted" has to survive compaction, and the guide has to say the
    sentence the narrator is least likely to reconstruct from a bare list —
    but only when there is such a node, because the static guide is at its
    token ceiling and a rule about an absent field is noise."""
    result = _rca_fixture()
    assert compact_rca(result)["nodes"]["revenue"].get("dropped_parents") is None
    assert rca_how_to_read(result) == RCA_HOW_TO_READ

    dropped = [{"parent": "pacing_baseline", "reason": "zero variance over fit window (held at 0)"}]
    result["nodes"]["revenue"]["dropped_parents"] = dropped
    out = compact_rca(result)
    assert out["nodes"]["revenue"]["dropped_parents"] == dropped

    guide = rca_how_to_read(result)
    assert guide.startswith(RCA_HOW_TO_READ)
    addendum = guide[len(RCA_HOW_TO_READ) :]
    assert "Attribution for `revenue` excludes `pacing_baseline`" in addendum
    assert "did not vary over the fit window" in addendum
    assert "`unexplained`" in addendum


def test_compact_rca_carries_the_observed_count_only_when_periods_were_undefined():
    """Roadmap S21. A fit through undefined periods is a fit on fewer
    observations than its window has periods, and the agent must quote the
    observed count. Carried, with the guide's sentence, only on such a node:
    an equal pair costs tokens on every node and says nothing."""
    result = _rca_fixture()
    node = result["nodes"]["revenue"]
    node["fit_window"] = {
        "start": "2024-01-01",
        "end": "2024-02-15",
        "n_periods": 46,
        "n_observed": 46,
    }
    assert compact_rca(result)["nodes"]["revenue"].get("fit_observed_periods") is None
    assert rca_how_to_read(result) == RCA_HOW_TO_READ

    node["fit_window"]["n_observed"] = 40
    node["unobserved_warnings"] = ["'revenue' was fitted on 40 observed of 46 day periods ..."]
    out = compact_rca(result)["nodes"]["revenue"]
    assert out["fit_periods"] == 46 and out["fit_observed_periods"] == 40
    assert out["unobserved_warnings"] == node["unobserved_warnings"]
    addendum = rca_how_to_read(result)[len(RCA_HOW_TO_READ) :]
    assert "`revenue` was fitted on 40 observed of 46 periods" in addendum
    assert "neither imputed nor dropped" in addendum


# The slice payload's top-level keys that need no reading rule: identity
# (`metric`, `dimension`, `grain`, `kind`), the headline numbers and the rows
# themselves, and three the guide covers another way (`caveats` is prose;
# `ci_status` and `attribution_method` are what the lines about
# `prob_concentrated` and `within`/`mix` explain).
_SELF_EXPLANATORY_SLICE_KEYS = {
    "metric",
    "dimension",
    "grain",
    "kind",
    "n_periods",
    "baseline",
    "actual",
    "gap",
    "slices",
    "caveats",
    "ci_status",
    "attribution_method",
}


def test_every_field_compact_slice_emits_has_a_line_in_the_guide():
    """Grill 2026-10-05 L13: `rollup` rode through `compact_slice` for a
    release with no line in `SLICE_HOW_TO_READ`, so an agent met `where:
    client` and a `reason` sentence with nothing saying it is plumbing rather
    than a caveat on the numbers. Enumerated from the function, not listed:
    the next field added to the payload has to be either explained or named
    above as self-explanatory."""
    import ast
    import inspect

    from breakdown.mcp import shaping

    keys = []
    for node in ast.walk(ast.parse(inspect.getsource(shaping.compact_slice))):
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "out":
            keys = [k.value for k in node.value.keys]
    assert "rollup" in keys and len(keys) > 15, "the scan lost the payload literal"
    unexplained = [
        k
        for k in keys
        if k not in _SELF_EXPLANATORY_SLICE_KEYS and f"`{k}" not in SLICE_HOW_TO_READ
    ]
    assert not unexplained, (
        f"compact_slice emits {unexplained} and SLICE_HOW_TO_READ never mentions them."
    )
    # And the line says the one thing that matters about it.
    assert "`where: sql`" in SLICE_HOW_TO_READ and "`where: client`" in SLICE_HOW_TO_READ
    assert "never narrate `where` or `reason` as a caveat" in SLICE_HOW_TO_READ


def test_the_rca_guide_says_an_interventions_interval_is_posterior_only():
    """Grill 2026-10-05 L8. A contribution's `ci_95` combines the coefficient
    posterior with a resampling of the windows; an intervention's does not —
    its window delta is a fact of two dates (`rca.py`, roadmap S24) — and the
    guide's one general sentence about `ci_95` let the two be read as the same
    kind of interval. The three statuses that null one are listed with it."""
    assert "step size's posterior only" in RCA_HOW_TO_READ
    assert "not resampled" in RCA_HOW_TO_READ
    for status in ("indicator_unchanged", "degenerate", "nonfinite_posterior"):
        assert f"`{status}`" in RCA_HOW_TO_READ
