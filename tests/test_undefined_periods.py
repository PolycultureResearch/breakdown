"""Roadmap S21: a node fitted *through* its undefined periods, not refused.

An undefined period (a rate whose denominator was zero) is a missing
observation. The local level keeps a state at every period; the likelihood is
conditioned only on the periods that have a value. On the NUTS path the Kalman
filter predicts without updating there, and on the explicit-latent paths the
likelihood is restricted to the observed periods. Trend, seasonality and the
regressors stay on the full spine — no row is ever dropped.

The first block checks the filters and state samplers against the dense
Gaussian algebra with rows of the observation matrix removed, so no sampler
runs. The fitted worlds below that are marked slow.
"""

import json

import numpy as np
import pandas as pd
import pytest

from breakdown.engine.model import (
    _SLOPE0_SD,
    MAX_UNOBSERVED_SHARE,
    MIN_FIT_PERIODS,
    _ffbs_local_level,
    _kalman_local_level_loglik,
    _kalman_local_linear_loglik,
    _observation_mask,
    _ppc_band,
    _prepare_series,
    _sample_local_linear,
    _unobserved_record,
    fit_metric,
    fit_window_record,
)
from breakdown.grains import build_grained
from breakdown.parser import Parser
from tests.synthetic import AGREE_MEAN_SE, AGREE_TAIL_SE

# --- the filters, against closed forms --------------------------------------


def _walk_cov(T: int, s2: float) -> np.ndarray:
    idx = np.arange(T)
    return s2 * (np.minimum.outer(idx, idx) + 1.0)


def _dense_loglik_observed(r, cov_level, o2, observed):
    """`log N(r[obs] | 0, (cov_level + o2 I)[obs, obs])` — the marginal
    likelihood of the observed periods alone."""
    idx = np.flatnonzero(observed)
    cov = (cov_level + o2 * np.eye(len(r)))[np.ix_(idx, idx)]
    rr = r[idx]
    sign, logdet = np.linalg.slogdet(cov)
    assert sign > 0
    return float(-0.5 * (len(idx) * np.log(2 * np.pi) + logdet + rr @ np.linalg.solve(cov, rr)))


def _gaps(T, seed=5, share=0.3, lead=False, tail=False):
    rng = np.random.default_rng(seed)
    observed = rng.random(T) > share
    if lead:
        observed[:3] = False
    if tail:
        observed[-3:] = False
    observed[T // 2] = True
    return observed


@pytest.mark.parametrize("lead, tail", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("s2, o2", [(0.05**2, 1.0), (0.5, 0.1), (1e-8, 0.3)])
def test_masked_kalman_loglik_is_the_marginal_of_the_observed_periods(s2, o2, lead, tail):
    """Predict-only at an unobserved period gives exactly the Gaussian marginal
    of the observed periods, so NUTS samples the posterior the explicit latent
    with a masked likelihood defines. The value placed at an unobserved period
    is never read: two different fillers give the same number."""
    import pytensor.tensor as pt

    rng = np.random.default_rng(7)
    T = 40
    r = np.cumsum(rng.normal(0, np.sqrt(s2), T)) + rng.normal(0, np.sqrt(o2), T)
    observed = _gaps(T, lead=lead, tail=tail)
    expected = _dense_loglik_observed(r, _walk_cov(T, s2), o2, observed)

    for filler in (0.0, 123.0):
        rf = np.where(observed, r, filler)
        ll = _kalman_local_level_loglik(
            pt.as_tensor(rf),
            pt.as_tensor(np.sqrt(s2)),
            pt.as_tensor(np.sqrt(o2)),
            observed=observed,
        ).eval()
        assert float(ll) == pytest.approx(expected, rel=1e-9, abs=1e-9)


def test_an_all_observed_mask_is_the_unmasked_filter():
    import pytensor.tensor as pt

    rng = np.random.default_rng(1)
    r = rng.normal(size=30)
    args = (pt.as_tensor(r), pt.as_tensor(0.2), pt.as_tensor(0.7))
    a = _kalman_local_level_loglik(*args).eval()
    b = _kalman_local_level_loglik(*args, observed=np.ones(30, dtype=bool)).eval()
    assert float(a) == pytest.approx(float(b), rel=1e-14)


def test_masked_ffbs_draws_match_the_conditional_posterior_of_the_level():
    """`level | r[obs]` in closed form: the prior precision plus `1/o2` on the
    observed diagonal only. The unobserved periods' level is drawn from that
    conditional, not filled — its variance is larger than its neighbours'."""
    rng = np.random.default_rng(11)
    T, s2, o2 = 10, 0.3, 0.5
    r_obs = np.cumsum(rng.normal(0, np.sqrt(s2), T)) + rng.normal(0, np.sqrt(o2), T)
    observed = np.array([1, 1, 0, 0, 1, 1, 0, 1, 1, 0], dtype=bool)

    prior_prec = np.linalg.inv(_walk_cov(T, s2))
    post_cov = np.linalg.inv(prior_prec + np.diag(observed / o2))
    post_mean = post_cov @ (np.where(observed, r_obs, 0.0) / o2)

    n = 40_000
    draws = _ffbs_local_level(
        np.tile(np.where(observed, r_obs, 0.0), (n, 1)),
        np.full(n, s2),
        np.full(n, o2),
        np.random.default_rng(3),
        observed=observed,
    )
    se_mean = np.sqrt(np.diag(post_cov) / n)
    assert np.all(np.abs(draws.mean(axis=0) - post_mean) < 5 * se_mean)
    assert np.allclose(np.cov(draws, rowvar=False), post_cov, atol=0.03 * post_cov.max())
    # The honest answer, computed rather than stated: the level is least
    # certain inside the unobserved run and at the unobserved last period.
    var = np.diag(post_cov)
    assert var[3] > var[1] and var[3] > var[4]
    assert var[9] > var[8]


# Local linear trend (roadmap S8), the same two checks.


def _recursion(slope0, eta, zeta):
    T = len(eta)
    level, slope = np.empty(T), np.empty(T)
    prev_level, prev_slope = 0.0, slope0
    for t in range(T):
        level[t] = prev_level + prev_slope + eta[t]
        slope[t] = prev_slope + zeta[t]
        prev_level, prev_slope = level[t], slope[t]
    return level, slope


def _dense_covs(T, s2, q2, v0=_SLOPE0_SD**2):
    basis = np.eye(1 + 2 * T)
    A = np.column_stack([np.concatenate(_recursion(w[0], w[1 : 1 + T], w[1 + T :])) for w in basis])
    var = np.concatenate([[v0], np.full(T, s2), np.full(T, q2)])
    return (A * var) @ A.T


@pytest.mark.parametrize("lead, tail", [(False, False), (True, True)])
@pytest.mark.parametrize(
    "s2, q2, o2", [(0.05**2, 0.001**2, 1.0), (0.3, 0.02, 0.1), (0.05**2, 0.0, 0.5)]
)
def test_masked_two_state_kalman_loglik_is_the_marginal_of_the_observed_periods(
    s2, q2, o2, lead, tail
):
    import pytensor.tensor as pt

    rng = np.random.default_rng(7)
    T = 40
    level, _ = _recursion(0.05, rng.normal(0, np.sqrt(s2), T), rng.normal(0, np.sqrt(q2), T))
    r = level + rng.normal(0, np.sqrt(o2), T)
    observed = _gaps(T, seed=9, lead=lead, tail=tail)
    expected = _dense_loglik_observed(r, _dense_covs(T, s2, q2)[:T, :T], o2, observed)
    ll = _kalman_local_linear_loglik(
        pt.as_tensor(np.where(observed, r, -50.0)),
        pt.as_tensor(np.sqrt(s2)),
        pt.as_tensor(np.sqrt(q2)),
        pt.as_tensor(np.sqrt(o2)),
        observed=observed,
    ).eval()
    assert float(ll) == pytest.approx(expected, rel=1e-9, abs=1e-9)


@pytest.mark.parametrize("q2", [0.02, 0.0])
def test_masked_simulation_smoother_matches_the_conditional_of_level_and_slope(q2):
    """Durbin & Koopman's missing-observation recursion: the drawn level path
    and last slope match the dense conditional given the observed periods,
    including an unobserved last period, whose slope is what a forecast uses."""
    rng = np.random.default_rng(11)
    T, s2, o2 = 9, 0.3, 0.5
    level, _ = _recursion(0.2, rng.normal(0, np.sqrt(s2), T), rng.normal(0, np.sqrt(q2), T))
    r_obs = level + rng.normal(0, np.sqrt(o2), T)
    observed = np.array([1, 0, 1, 1, 0, 0, 1, 1, 0], dtype=bool)

    prior = _dense_covs(T, s2, q2)
    idx = np.flatnonzero(observed)
    H = np.hstack([np.eye(T), np.zeros((T, T))])[idx]
    S = H @ prior @ H.T + o2 * np.eye(len(idx))
    gain = prior @ H.T @ np.linalg.inv(S)
    post_mean = gain @ r_obs[idx]
    post_cov = prior - gain @ H @ prior
    keep = list(range(T)) + [2 * T - 1]

    n = 40_000
    lvl, slope_end = _sample_local_linear(
        np.tile(np.where(observed, r_obs, 0.0), (n, 1)),
        np.full(n, s2),
        np.full(n, q2),
        np.full(n, o2),
        np.random.default_rng(3),
        observed=observed,
    )
    draws = np.column_stack([lvl, slope_end])
    cov = post_cov[np.ix_(keep, keep)]
    se_mean = np.sqrt(np.diag(cov) / n)
    assert np.all(np.abs(draws.mean(axis=0) - post_mean[keep]) < 5 * se_mean)
    assert np.allclose(np.cov(draws, rowvar=False), cov, atol=0.03 * cov.max())


# --- the policy: what is unobserved, and what is still refused --------------

_DAY_YAML = """
metrics:
  - name: x
    source: dbt.metric.x
  - name: y
    source: dbt.metric.y
    kind: rate
    no_denominator: "synthetic test rate"
    parents: [x]
{extra}
"""


def _day_tree(extra=""):
    return Parser(_DAY_YAML.format(extra=extra)).dag


def _day_frame(n, seed=4, beta=0.5, y_gaps=(), x_gaps=()):
    rng = np.random.default_rng(seed)
    x = 100.0 + np.cumsum(rng.normal(0, 1.0, n))
    level = np.cumsum(rng.normal(0, 0.3, n))
    y = beta * x + level + rng.normal(0, 1.0, n)
    y[list(y_gaps)] = np.nan
    x[list(x_gaps)] = np.nan
    return pd.DataFrame({"date": pd.date_range("2024-01-01", periods=n), "x": x, "y": y})


def test_the_mask_names_whose_gap_each_unobserved_period_was():
    """The target's own undefined periods, and a parent's read at its lag:
    a parent undefined on day 4 with lag 2 costs the child day 6."""
    dag = _day_tree("    lags: {x: 2}")
    defn = dag.nodes["y"]["definition"]
    frame = _day_frame(20, y_gaps=[10], x_gaps=[4])
    observed, by = _observation_mask(defn, "y", ["x"], frame)
    assert len(observed) == 18  # the 2-period lag trim
    # Positions are after the trim: day 10 -> 8; parent day 4 at lag 2 -> day 6 -> 4.
    assert list(np.flatnonzero(~observed)) == [4, 8]
    assert by == {"y": 1, "x": 1}


def test_a_formula_with_no_value_is_unobserved_under_its_own_name():
    """A zero denominator inside a formula: every input defined, the
    identity not finite. Named `<formula>`, never silently dropped."""
    yaml = """
metrics:
  - name: a
    source: dbt.metric.a
  - name: b
    source: dbt.metric.b
  - name: r
    source: dbt.metric.r
    formula: "a / b"
    parents: [a, b]
"""
    defn = Parser(yaml).dag.nodes["r"]["definition"]
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=6),
            "a": [1.0, 2, 3, 4, 5, 6],
            "b": [1.0, 1, 0, 1, np.nan, 1],
            "r": [1.0, 2, 3, 4, 5, 6],
        }
    )
    observed, by = _observation_mask(defn, "r", ["a", "b"], frame)
    assert list(np.flatnonzero(~observed)) == [2, 4]
    assert by == {"b": 1, "<formula>": 1}


def test_normalization_is_over_the_observed_periods_and_the_placeholder_is_zero():
    dag = _day_tree()
    defn = dag.nodes["y"]["definition"]
    frame = _day_frame(30, y_gaps=[3, 7], x_gaps=[12])
    observed, _ = _observation_mask(defn, "y", ["x"], frame)
    y, X, _, y_mean, y_std, x_stds, dates, fitted, _ = _prepare_series(
        defn, ["x"], frame, "y", observed=observed
    )
    assert len(y) == len(dates) == 30 and fitted == ["x"]
    assert np.isfinite(y).all() and np.isfinite(X).all()
    assert (y[~observed] == 0).all() and (X[~observed] == 0).all()
    assert y_mean == pytest.approx(frame["y"].to_numpy()[observed].mean())
    assert y_std == pytest.approx(frame["y"].to_numpy()[observed].std(ddof=1))
    assert x_stds[0] == pytest.approx(frame["x"].to_numpy()[observed].std(ddof=1))


def test_the_floor_counts_observed_periods_not_spine_periods():
    """Fourteen days with five undefined is nine observations, below the
    floor of ten — refused, and the message says why it is nine."""
    frame = _day_frame(14, y_gaps=[2, 4, 6, 8, 10])
    with pytest.raises(ValueError) as e:
        fit_metric(_day_tree(), frame, "y", draws=50, tune=50)
    msg = str(e.value)
    assert f"Only 9 observed whole day periods to fit 'y' on (need >= {MIN_FIT_PERIODS})" in msg
    assert "5 of the periods left have no value" in msg


def test_a_series_mostly_undefined_is_refused_with_a_coarser_grain_as_the_remedy():
    n = 40
    gaps = list(range(0, n, 2)) + [1]  # 21 of 40
    frame = _day_frame(n, y_gaps=gaps)
    with pytest.raises(ValueError) as e:
        fit_metric(_day_tree(), frame, "y", draws=50, tune=50)
    msg = str(e.value)
    assert f"more than the {MAX_UNOBSERVED_SHARE:.0%} a fit runs through" in msg
    assert "21 of its 40 fitted day periods" in msg
    assert "one grain coarser" in msg


def test_an_infinite_value_is_refused_not_treated_as_undefined():
    """Rule 1: an infinity is a value computed wrongly upstream, not a
    period with no value — fitting through it would pass a defect off as a
    fact about the world."""
    frame = _day_frame(30)
    frame.loc[7, "x"] = np.inf
    with pytest.raises(ValueError, match=r"Cannot fit over infinite values: 'x' on 1 period"):
        fit_metric(_day_tree(), frame, "y", draws=50, tune=50)


def test_the_disclosure_is_bounded_and_absent_on_a_full_fit():
    dates = pd.date_range("2024-01-01", periods=100)
    assert _unobserved_record("y", "day", dates, np.ones(100, dtype=bool), {}) == (None, [])
    observed = np.ones(100, dtype=bool)
    observed[::4] = False
    record, (msg,) = _unobserved_record("y", "day", dates, observed, {"y": 25})
    assert record["n_unobserved"] == 25 and record["share"] == 0.25
    assert len(record["dates"]) == 20 and record["dates_truncated"]
    assert record["by_series"] == {"y": 25}
    assert "fitted on 75 observed of 100 day periods" in msg


def test_the_band_spans_the_calendar_with_nulls_where_nothing_was_observed():
    """Rule 3: no NaN reaches an encoder. The unobserved periods are `null`
    in both the line and the band, named in `unobserved`, and `outside`
    indexes the calendar, not the observed subsequence."""
    dates = pd.date_range("2024-01-01", periods=6)
    observed = np.array([1, 0, 1, 1, 0, 1], dtype=bool)
    y = np.array([0.0, 0.0, 0.1, 9.0, 0.0, -0.1])  # the 9.0 is far outside
    y_rep = np.random.default_rng(0).normal(size=(200, 4))
    band = _ppc_band(y, y_rep, dates, 10.0, 2.0, False, "y", observed=observed)
    assert band["reason"] is None
    assert band["n_periods"] == 6 and band["n_observed"] == 4
    assert band["unobserved"] == [1, 4]
    assert band["observed"][1] is None and band["replicated"]["hi95"][4] is None
    assert band["outside"] == [3]
    json.dumps(band, allow_nan=False)
    # A mask that does not match the fitted periods is withheld by name.
    assert _ppc_band(y, y_rep, dates, 0, 1, False, "y", observed=observed[:5])["reason"]


class _StubFit:
    def __init__(self, observed, diagnostics):
        self.dates = pd.date_range("2024-01-01", periods=len(observed))
        self.observed = observed
        self.diagnostics = diagnostics


def test_fit_window_carries_the_observed_count_on_every_fit():
    full = fit_window_record(_StubFit(np.ones(5, dtype=bool), {}))
    assert full["n_periods"] == full["n_observed"] == 5 and full["unobserved"] is None
    block = {"n_unobserved": 2}
    gappy = fit_window_record(
        _StubFit(np.array([1, 0, 1, 0, 1], dtype=bool), {"unobserved": block})
    )
    assert gappy["n_observed"] == 3 and gappy["unobserved"] is block


# --- fitted worlds (slow) ---------------------------------------------------
#
# The motivating case: a B2B tree's `sales_cycle_days` is the mean cycle of
# the deals closed that week, so in a week with no closes it has no value.
# Planted here at week grain with a known coefficient on a parent.

_MERIDIAN_YAML = """
metrics:
  - name: deals_closed
    source: dbt.metric.deals_closed
    grain: week
  - name: deal_size
    source: dbt.metric.deal_size
    grain: week
    kind: stock
  - name: sales_cycle_days
    source: dbt.metric.sales_cycle_days
    grain: week
    kind: rate
    denominator: deals_closed
    parents: [deal_size]
  - name: bookings
    source: dbt.metric.bookings
    grain: week
    parents: [sales_cycle_days]
"""

_CYCLE_BETA = 0.8
_BOOKINGS_BETA = -2.0


def _meridian_world(n_weeks=110, seed=21, quiet_tail=0):
    """Weekly closes ~ Poisson(1.4), so about a quarter of weeks close nothing
    and the cycle is undefined there. `quiet_tail` forces closes in the last
    weeks, so an analysis window there has every period defined (the
    attribution windows refuse an undefined parent period by C29; this is
    about the fit)."""
    rng = np.random.default_rng(seed)
    weeks = pd.date_range("2024-01-01", periods=n_weeks, freq="W-MON")
    closes = rng.poisson(1.4, n_weeks).astype(float)
    if quiet_tail:
        closes[-quiet_tail:] = np.maximum(closes[-quiet_tail:], 1.0)
    size = 50.0 + np.cumsum(rng.normal(0, 2.0, n_weeks))
    level = np.cumsum(rng.normal(0, 0.4, n_weeks))
    cycle = 30.0 + _CYCLE_BETA * size + level + rng.normal(0, 2.0, n_weeks)
    bookings = 400.0 + _BOOKINGS_BETA * cycle + np.cumsum(rng.normal(0, 1.0, n_weeks))
    bookings += rng.normal(0, 3.0, n_weeks)
    cycle[closes == 0] = np.nan
    frames = {
        "deals_closed": pd.DataFrame({"date": weeks, "deals_closed": closes}),
        "deal_size": pd.DataFrame({"date": weeks, "deal_size": size}),
        "sales_cycle_days": pd.DataFrame({"date": weeks, "sales_cycle_days": cycle}),
        "bookings": pd.DataFrame({"date": weeks, "bookings": bookings}),
    }
    names = list(frames)
    data = build_grained(
        frames,
        {n: "week" for n in names},
        {
            "deals_closed": "flow",
            "deal_size": "stock",
            "sales_cycle_days": "rate",
            "bookings": "flow",
        },
        denominator_of={"sales_cycle_days": "deals_closed"},
    )
    return Parser(_MERIDIAN_YAML).dag, data, closes == 0


@pytest.mark.slow
def test_a_planted_rate_with_dark_weeks_recovers_its_coefficient():
    """The S21 acceptance world: fitted through its zero-close weeks rather
    than refused, the planted coefficient sits inside its 95% interval, and
    the fit says on its face how many weeks it observed and which it did not."""
    dag, data, dark = _meridian_world()
    assert 0.15 < dark.mean() < 0.4  # the world is the case, not a corner of it

    fit = fit_metric(dag, data, "sales_cycle_days", draws=500, random_seed=0)

    b = fit.trace.posterior["beta_raw"].values.reshape(-1)
    lo, hi = np.quantile(b, [0.025, 0.975])
    assert lo < _CYCLE_BETA < hi, (lo, hi)

    dx = fit.diagnostics
    assert dx["n_periods"] == len(dark) and dx["n_observed"] == int((~dark).sum())
    assert dx["unobserved"]["by_series"] == {"sales_cycle_days": int(dark.sum())}
    first_dark = pd.date_range("2024-01-01", periods=len(dark), freq="W-MON")[dark][0]
    assert dx["unobserved"]["dates"][0] == str(first_dark.date())
    (msg,) = dx["unobserved_warnings"]
    assert f"fitted on {int((~dark).sum())} observed of {len(dark)} week periods" in msg
    assert list(fit.observed) == list(~dark)
    # The level keeps a state at every week, finite, and the PPC compared the
    # observed weeks only.
    trend = fit.trace.posterior["trend"].values
    assert trend.shape[-1] == len(dark) and np.isfinite(trend).all()
    assert dx["ppc_status"] in ("ok", "moderate", "severe")
    assert fit.ppc_band["n_observed"] == int((~dark).sum())
    assert fit.ppc_band["unobserved"] == list(np.flatnonzero(dark))
    # Rule 3: everything a route would serialize encodes strictly.
    json.dumps(dx, allow_nan=False)
    json.dumps(fit.ppc_band, allow_nan=False)
    json.dumps(fit_window_record(fit), allow_nan=False)


def _gappy_s25_world(n=120, seed=8):
    rng = np.random.default_rng(seed)
    x = 100.0 + np.cumsum(rng.normal(0, 1.0, n))
    level = 0.05 * np.arange(n) + np.cumsum(rng.normal(0, 0.4, n))
    weekly = 2.0 * np.sin(2 * np.pi * np.arange(n) / 7)
    y = 0.5 * x + level + weekly + rng.normal(0, 1.0, n)
    y[rng.random(n) < 0.15] = np.nan
    y[50:56] = np.nan  # a dark run, where the level's variance has to grow
    y[-2:] = np.nan  # and the last periods, which a forecast starts from
    x[rng.random(n) < 0.05] = np.nan
    return pd.DataFrame({"date": pd.date_range("2024-01-01", periods=n), "x": x, "y": y})


@pytest.mark.slow
@pytest.mark.parametrize("trend_line", ["", "    trend: {kind: local_linear}"])
def test_masked_kalman_and_masked_explicit_latent_sample_the_same_posterior(
    monkeypatch, trend_line
):
    """S21's agreement test, on S25's template: the Kalman filter predicting
    through the unobserved periods and the explicit latent with its
    likelihood indexed to the observed ones are one model. Every sampled
    parameter, and the recovered level at an observed period, inside the dark
    run and at the unobserved last period, agree within four Monte-Carlo
    standard errors on the means and five on both tail quantiles
    (`tests/synthetic.py` says why). Undefined periods in
    the target *and* in the parent, so both causes are exercised.

    A failure means the masked filter, the masked state sampler or the
    explicit form's indexing is wrong, and is investigated, never re-pinned.
    """
    import arviz as az

    import breakdown.engine.model as model

    dag = _day_tree(
        "    seasonality:\n      - period: 7\n        name: weekly\n"
        + (trend_line + "\n" if trend_line else "")
    )
    frame = _gappy_s25_world()
    new = fit_metric(dag, frame, "y", draws=500, random_seed=3)
    monkeypatch.setattr(
        model, "_level_is_marginalized", lambda method, likelihood="gaussian": False
    )
    old = fit_metric(dag, frame, "y", draws=500, random_seed=3)

    assert "trend_z" in old.trace.posterior and "trend_z" not in new.trace.posterior
    assert new.diagnostics["unobserved"] == old.diagnostics["unobserved"]
    assert set(new.diagnostics["unobserved"]["by_series"]) == {"y", "x"}

    def mcse(x, method="mean", prob=None):
        kw = {"prob": prob} if prob is not None else {}
        return float(np.ravel(az.mcse(x, method=method, **kw))[0])

    names = ["alpha", "sigma_obs", "sigma_trend", "beta_x", "sin_weekly_h1", "cos_weekly_h1"]
    if trend_line:
        names += ["sigma_slope", "trend_slope_end"]
    pairs = [(n, old.trace.posterior[n].values, new.trace.posterior[n].values) for n in names]
    T = new.trace.posterior["trend"].shape[-1]
    assert not new.observed[52] and not new.observed[T - 1] and new.observed[10]
    for j in (10, 52, T - 1):
        pairs.append(
            (
                f"trend[{j}]",
                old.trace.posterior["trend"].values[..., j],
                new.trace.posterior["trend"].values[..., j],
            )
        )
    for name, a, b in pairs:
        se = np.hypot(mcse(a), mcse(b))
        assert abs(a.mean() - b.mean()) < AGREE_MEAN_SE * se, (name, a.mean(), b.mean(), se)
        for q in (0.05, 0.95):
            qa, qb = np.quantile(a, q), np.quantile(b, q)
            q_se = np.hypot(mcse(a, "quantile", q), mcse(b, "quantile", q))
            assert abs(qa - qb) < AGREE_TAIL_SE * q_se, (name, q, qa, qb, q_se)

    # The level is least certain inside the dark run — computed, not stated.
    sd = new.trace.posterior["trend"].values.reshape(-1, T).std(axis=0)
    assert sd[52] > sd[10]
    for fit in (new, old):
        assert fit.diagnostics["ppc_status"] != "unavailable"
        assert fit.ppc_band["reason"] is None


@pytest.mark.slow
def test_rca_and_whatif_run_through_a_tree_with_dark_weeks():
    """End to end: the gappy rate is a fitted node *and* the parent of a
    fitted node. Both are attributed (status `ok`, not `fit_failed`), each
    says how many weeks it observed and whose gap the rest were, and nothing
    non-finite reaches the payload — RCA or what-if (rule 3)."""
    from breakdown.engine.rca import run_rca
    from breakdown.engine.simulate import ScenarioRequest, run_scenario
    from breakdown.mcp.shaping import compact_rca, rca_how_to_read

    dag, data, dark = _meridian_world(quiet_tail=20)
    weeks = pd.date_range("2024-01-01", periods=len(dark), freq="W-MON")
    ref = (str(weeks[-16].date()), str((weeks[-9] + pd.Timedelta(days=6)).date()))
    an = (str(weeks[-8].date()), str((weeks[-1] + pd.Timedelta(days=6)).date()))

    result = run_rca(
        dag,
        data,
        {},
        "bookings",
        analysis_start=an[0],
        analysis_end=an[1],
        reference_start=ref[0],
        reference_end=ref[1],
        draws=300,
    )
    json.dumps(result, allow_nan=False)
    n_dark_fit = int(dark[: len(dark) - 8].sum())  # the fit ends at the analysis window

    cycle = result["nodes"]["sales_cycle_days"]
    assert cycle["status"] == "ok", cycle["status_reason"]
    fw = cycle["fit_window"]
    assert fw["n_periods"] - fw["n_observed"] == n_dark_fit > 0
    assert fw["unobserved"]["by_series"] == {"sales_cycle_days": n_dark_fit}
    assert cycle["unobserved_warnings"]

    bookings = result["nodes"]["bookings"]
    assert bookings["status"] == "ok", bookings["status_reason"]
    # The child's own series is complete; its periods are unobserved because
    # the parent its regression needs had no value there — and it says so.
    assert bookings["fit_window"]["unobserved"]["by_series"] == {"sales_cycle_days": n_dark_fit}
    assert [c["parent"] for c in bookings["contributions"]] == ["sales_cycle_days"]

    out = compact_rca(result)
    assert out["nodes"]["bookings"]["fit_observed_periods"] == fw["n_observed"]
    assert "fitted on" in rca_how_to_read(result).split(RCA_GUIDE_END)[-1]

    scenario = ScenarioRequest(
        baseline_start=ref[0],
        baseline_end=ref[1],
        interventions=[{"metric": "deal_size", "mode": "pct", "value": 10.0}],
    )
    sim = run_scenario(dag, data, {}, scenario, draws=300)
    json.dumps(sim, allow_nan=False)
    assert sim["nodes"]["bookings"]["status"] == "affected"


RCA_GUIDE_END = "interval: never add it to `ci_95` or narrate it as one."
