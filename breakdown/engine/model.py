"""Bayesian structural time series (BSTS) fitting for metric-tree nodes.

`fit_metric` is the entry point: given the metric DAG and a tidy DataFrame of
metric time series, it fits one node's model and returns a `FitResult` (the
trace plus the normalization constants, fitted date index, and fit metadata the
rest of the system needs). It holds no state — callers own the trace cache.

Window-over-window attribution (Shapley and posterior-based) lives in
`breakdown.engine.rca`; only the pure Shapley computation is defined here.
"""

import inspect
import logging
import math
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Dict, List, Optional, Tuple

import networkx as nx
import numpy as np
import pandas as pd

from breakdown.engine.compile_cache import ensure_safe_compile_cache
from breakdown.engine.stats import effectively_constant
from breakdown.formula import eval_formula
from breakdown.grains import ensure_grained, fit_grain, floor_period, next_start
from breakdown.parser import MetricDefinition

# `pymc`, `arviz` and `pytensor` are imported *inside* the five functions that
# use them, not here. They are ~80% of the process's import cost (2.3s of 2.5s
# locally, and this module sits on `breakdown.api.main`'s import path), which on
# a shared-CPU VM is the difference between a server that binds its port in
# seconds and one that takes ~43s — long enough that Fly's proxy gave up on the
# public demo and returned 503 to the first visitor after every idle period.
# Nothing at module scope touches them, so deferring costs nothing at runtime:
# the first fit pays a one-time import, and `warm_inference_imports` below is
# what keeps even that off the user's first click.
#
# `test_api_import_does_not_load_pymc` pins this — it is easy to undo by adding
# one convenient top-level import.

logger = logging.getLogger(__name__)

# Minimum whole periods (at the node's grain, after lag trimming) a fit needs.
# `breakdown doctor` reports per-metric readiness against the same number.
MIN_FIT_PERIODS = 10


def _enforce_fit_length(
    target: str,
    grain: str,
    n_joined: int,
    n_windowed: int,
    max_lag: int,
    fit_end: Optional[str],
    fit_start: Optional[str] = None,
    n_unobserved: int = 0,
) -> None:
    """Refuse a fit that would train on fewer than `MIN_FIT_PERIODS` periods.

    One check on the one path every fit takes, counting what the fit will
    actually train on: whole periods at the node's own grain surviving the
    inner join with its parents (`GrainedData.fit_frame`), then the `fit_end`
    whole-period cut, then the lag trim, then — since roadmap S21 — the
    periods with no observation (`n_unobserved`, see `_observation_mask`).
    The floor counts *observed* periods: a fit through undefined periods has
    a likelihood term only for the ones with a value, and a floor on spine
    periods would let ten periods with three values in them through.
    It used to be two checks — one behind
    `fit_end is not None`, one behind `lags` — so neither `POST /analyze`'s
    default nor `run_scenario`'s ever ran it, and a three-observation series
    fitted and reported `fit_quality: "ok"` while `breakdown doctor` called the
    same metric "not fittable yet" and the README named 10 periods as the floor.

    Refusing rather than fitting-and-flagging, for three reasons. The model
    carries one latent trend state per observation, so a series this short has
    more latent parameters than data points and its intervals are not a
    measurement of anything — `_advi_diagnostics` only checks that the ELBO
    stopped moving, which such a fit does happily. `run_rca` already degrades a
    raised fit to a per-node `fit_failed` status carrying this message, so one
    thin node reports its own baseline/actual/gap (read off the data, not the
    model) and the rest of the tree still answers: refusal here costs a demo
    nothing and buys the operator the reason. And a flag on a number that is
    still returned is an invitation to use it, which is the failure mode this
    project exists to avoid.
    """
    n_fit = n_windowed - max_lag - n_unobserved
    if n_fit >= MIN_FIT_PERIODS:
        return
    how = [f"{n_joined} whole {grain} periods cover '{target}' and its parents"]
    if fit_end is not None and fit_start is not None:
        how.append(
            f"{n_windowed} of them start on or after the node's fit_start={fit_start} "
            f"and end on or before fit_end={fit_end}"
        )
    elif fit_end is not None:
        how.append(f"{n_windowed} of them end on or before fit_end={fit_end}")
    elif fit_start is not None:
        how.append(f"{n_windowed} of them start on or after the node's fit_start={fit_start}")
    if max_lag:
        how.append(f"the {max_lag}-period max lag trims {max_lag} more")
    if n_unobserved:
        how.append(
            f"{n_unobserved} of the periods left have no value to fit on "
            f"(undefined in '{target}' or in a parent it reads)"
        )
    raise ValueError(
        f"Only {n_fit} {'observed ' if n_unobserved else ''}whole {grain} periods "
        f"to fit '{target}' on "
        f"(need >= {MIN_FIT_PERIODS})."
        + (" " + "; ".join(how) + "." if len(how) > 1 else "")
        + " The model carries one latent trend state per period, so a series "
        "this short has more latent parameters than observations and its "
        "credible intervals would not mean anything. Widen the window, or wait "
        "for history to accumulate — `breakdown doctor --tree … --start-date … "
        "--end-date …` reports the same count per metric."
        + (
            " The node's own `fit_start` is what cut this window; move it earlier "
            "or declare the regime change as an intervention instead."
            if fit_start is not None
            else ""
        )
    )


@dataclass
class FitResult:
    """Everything a caller needs from one node's fit, not just the trace.

    `fit_metric` used to return a bare `arviz.InferenceData`, discarding the
    normalization constants, the effective date index, and the fit metadata.
    Downstream code (RCA's trend/seasonal decomposition, window-keyed caching,
    business-unit rendering) all need those pieces, so they are carried here.
    """

    trace: Any  # arviz.InferenceData
    target: str
    # The regressor parents the model was actually fitted on: in
    # `list(dag.predecessors(target))` order with any dropped parent removed.
    # This, not the DAG's parent list, is the axis order of `beta` /
    # `beta_raw`, so every consumer that indexes a coefficient walks this list
    # (see `dropped_parents` below). `[]` for roots and formula nodes.
    parents: List[str]
    y_mean: float  # of the fitted y series (residual for formula nodes)
    y_std: float
    x_stds: Optional[np.ndarray]  # per-parent stds of the (lag-shifted) regressors, None if no X
    dates: (
        pd.DatetimeIndex
    )  # period starts actually used in the fit (after lag trim and fit_end cut)
    inference_method: str  # "nuts" | "advi"
    fit_end: Optional[str] = None  # exclusive upper date bound of the fit; None = full window
    grain: str = "day"  # the grain the fit ran at (the node's own)
    diagnostics: Dict[str, Any] = field(default_factory=dict)  # populated by T8
    # Memoized JSON-safe `az.summary` of `trace`, filled in on first request by
    # the API's `_fit_summary`. The trace is immutable once fitted, so its
    # summary is too. Declared here rather than attached ad hoc from outside:
    # summarizing an 830-day trace costs ~1.1s, so a `slots=True` added here
    # later would silently turn the memo off and put that second back on every
    # `GET /metrics/{name}` — a defect no test would name.
    summary_json: Optional[Dict[str, Any]] = None
    # Roadmap S10: the per-period observed-vs-replicated band S3's p-values are
    # a summary of (see `_ppc_band`). A field of its own rather than a key in
    # `diagnostics`, and that placement is the design decision: `diagnostics`
    # is copied wholesale onto `GET /metrics/{name}`, and its `ppc` block is
    # copied onto every RCA node and shaped into every MCP payload. This array
    # scales with the fitted window, so riding in there would put ~88 kB on
    # each of a 106-metric RCA's nodes and hand an agent a decomposition it
    # cannot read. Here it can only reach the one route that asks for it.
    ppc_band: Optional[Dict[str, Any]] = None
    # Issue #113: parents left out of the design matrix because their column
    # had zero variance over the fit window, each as `{"parent", "reason"}`.
    # A constant regressor is not identified — its column is a multiple of
    # the intercept's — and carries no information about the target's
    # movement, so leaving it out cannot change the posterior on the parents
    # that were fitted; what is lost is a claim the data could not support.
    # Empty on a fit that dropped nothing. At most one entry per parent, so
    # bounded by the tree rather than by the loaded window.
    dropped_parents: List[Dict[str, str]] = field(default_factory=list)
    # Roadmap S24: the declared interventions the model was actually fitted
    # on — YAML order minus any dropped — each as the record
    # `intervention_record` builds (`name`, snapped `date`, `kind`, `until`,
    # `learn_from`). This is the axis of `beta_intervention` /
    # `beta_intervention_raw`, a *separate* axis from `parents`: the parent
    # list is the axis of `beta`, every consumer walks it positionally, and
    # appending to it would have shifted a coefficient onto the wrong parent
    # in whichever consumer was not updated. `[]` on a node that declares none.
    interventions: List[Dict[str, Any]] = field(default_factory=list)
    # The interventions left out because their indicator was constant over
    # the fit window (no instance inside it, or on for every period), each
    # `{"intervention", "date", "kind", "reason"}` in the #113 shape. One
    # entry per declared intervention at most — bounded by the tree.
    dropped_interventions: List[Dict[str, str]] = field(default_factory=list)
    # The node's declared `fit_start` (ISO date) when it cut the window, so a
    # reader of `dates[0]` can tell "the data starts here" from "the author
    # said to start here". None when the node declares none.
    fit_start: Optional[str] = None
    # Roadmap S8: the trend this fit carried, as `trend_kind` resolved it —
    # `"level"` (flat forecast) or `"local_linear"` (the posterior then holds
    # `trend_slope_end`, and `trend_at` extrapolates it).
    trend_kind: str = "level"
    # Roadmap S20: the observation model the node was fitted with (one of
    # `parser.LIKELIHOODS`). Anything that rebuilds a predictive distribution
    # from the trace reads this and draws through `observation_draws`.
    likelihood: str = "gaussian"
    # Roadmap S21: one boolean per period in `dates` — whether the period had
    # a value the likelihood conditioned on (see `_observation_mask`). None on
    # a FitResult built by hand, which reads as every period observed.
    # `diagnostics["unobserved"]` is its disclosure.
    observed: Optional[np.ndarray] = None


def fit_window_record(fit: "FitResult") -> Dict[str, Any]:
    """The periods a fit trained on, in the shape every surface publishes.

    `start`/`end`/`n_periods` are the fitted spine. `n_observed` (roadmap
    S21) is how many of those periods had a value the likelihood conditioned
    on — equal to `n_periods` on a fully observed fit, and always present so
    the equality is stated rather than inferred. `unobserved` is the
    disclosure block (`diagnostics["unobserved"]`) or None. One builder, so
    the RCA node and `GET /metrics/{name}` cannot count differently.
    """
    n_periods = int(len(fit.dates))
    observed = getattr(fit, "observed", None)
    return {
        "start": str(fit.dates[0].date()),
        "end": str(fit.dates[-1].date()),
        "n_periods": n_periods,
        "n_observed": int(np.asarray(observed).sum()) if observed is not None else n_periods,
        "unobserved": (fit.diagnostics or {}).get("unobserved"),
    }


def scale_prior_params(distribution: str, params: Dict[str, Any], scale: float) -> Dict[str, Any]:
    """
    Translate raw-scale (business-unit) prior parameters into normalized space.

    The model regresses z-scored y on z-scored x, so a raw-scale coefficient
    beta_raw maps to beta_norm = beta_raw * (x_std / y_std). `scale` is that
    x_std / y_std factor for one parent.
    """
    if distribution == "Normal":
        return {"mu": params.get("mu", 0.0) * scale, "sigma": params.get("sigma", 1.0) * scale}
    if distribution == "HalfNormal":
        return {"sigma": params.get("sigma", 1.0) * scale}
    if distribution == "Exponential":
        # Scaling an Exponential(lam) variable by s divides the rate by s.
        return {"lam": params.get("lam", 1.0) / scale}
    if distribution == "LogNormal":
        # Scaling a LogNormal by s shifts mu by log(s); sigma is unchanged.
        return {"mu": params.get("mu", 0.0) + np.log(scale), "sigma": params.get("sigma", 1.0)}
    raise ValueError(
        f"Unsupported prior distribution: '{distribution}'. "
        "Must be one of: Normal, HalfNormal, Exponential, LogNormal"
    )


# Prior distributions supported on an edge. Names, not the PyMC classes
# themselves, so this module imports without pymc (see the import note above);
# resolved with `getattr(pm, ...)` at the one call site. `Prior` in parser.py
# validates against the same set at parse time, so an unknown name cannot
# reach that lookup from a tree — the guard there is for direct callers.
_PRIOR_DISTRIBUTIONS = frozenset({"Normal", "HalfNormal", "Exponential", "LogNormal"})


#: Most parents a formula node may have and still be attributed exactly.
#:
#: The enumeration below is O(2^n) and RCA runs it six times per formula node
#: (three exact games, three over the bootstrap replicates), all while holding
#: the caller's per-tree lock — so the cost doubles per parent and serializes
#: every other request behind it. End to end through `run_rca` on a developer
#: laptop: 10 parents ~3.5s, 12 ~20s, 14 ~80s.
#:
#: 10 matches `_MAX_SOURCES` in `breakdown.engine.simulate`, which caps the
#: identical enumeration over scenario sources. Refusing is deliberate: a
#: sampled or truncated Shapley value is a *different number*, and this project
#: does not substitute one quietly for the one the author asked for.
MAX_SHAPLEY_PARENTS = 10


def compute_shapley(
    formula: str,
    parent_names: List[str],
    baselines: Dict[str, Any],
    actuals: Dict[str, Any],
    node: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Distribute the gap between formula(actuals) and formula(baselines) across
    each parent using exact Shapley values (full coalition enumeration, O(2^n)).

    Values may be scalars or equal-length 1-d arrays. Arrays run one Shapley
    game per position (the per-day path: position = analysis-window day), with
    each coalition evaluated in a single vectorized formula call. The return
    type mirrors the input: Dict[str, float] for all-scalar inputs,
    Dict[str, np.ndarray] otherwise. Length-1 arrays/scalars broadcast.

    By Shapley efficiency the values sum (per position) to
    formula(actuals) - formula(baselines).

    Refuses more than `MAX_SHAPLEY_PARENTS` parents — see that constant.
    `node` is the metric being attributed; it only names the node in that
    refusal, so callers that have it should pass it.
    """
    n = len(parent_names)
    if n == 0:
        return {}
    if n > MAX_SHAPLEY_PARENTS:
        who = f"'{node}'" if node else f"with formula '{formula}'"
        raise ValueError(
            f"Formula node {who} has too many parents for exact Shapley "
            f"attribution: {n} parents, at most {MAX_SHAPLEY_PARENTS} are "
            "supported (the coalition enumeration is O(2^n), so each extra "
            "parent doubles the work). Split the node into intermediate sums — "
            "group some parents under their own formula node and make that node "
            "the parent here — which preserves the identity and keeps every "
            "attribution exact."
        )

    array_input = any(
        isinstance(v, np.ndarray) and v.ndim > 0 for v in [*baselines.values(), *actuals.values()]
    )
    b_arr = {p: np.atleast_1d(np.asarray(baselines[p], dtype=float)) for p in parent_names}
    a_arr = {p: np.atleast_1d(np.asarray(actuals[p], dtype=float)) for p in parent_names}
    length = max(arr.shape[0] for arr in [*b_arr.values(), *a_arr.values()])
    for label, vals in (("baselines", b_arr), ("actuals", a_arr)):
        for p, arr in vals.items():
            if arr.shape[0] == 1 and length > 1:
                vals[p] = np.full(length, arr[0])
            elif arr.shape[0] != length:
                raise ValueError(
                    f"compute_shapley: {label}['{p}'] has length {arr.shape[0]}, expected {length}."
                )

    shapley: Dict[str, Any] = {}
    for player in parent_names:
        others = [p for p in parent_names if p != player]
        phi = np.zeros(length)
        for r in range(n):
            for coalition in combinations(others, r):
                coalition_set = set(coalition)
                weight = math.factorial(r) * math.factorial(n - r - 1) / math.factorial(n)

                vals_with = {
                    p: a_arr[p] if (p in coalition_set or p == player) else b_arr[p]
                    for p in parent_names
                }
                vals_without = {
                    p: a_arr[p] if p in coalition_set else b_arr[p] for p in parent_names
                }
                # `eval_formula` already silences numpy's warnings internally
                # (they are fatal under its restricted globals), but a formula
                # that produced an `inf` there makes this subtraction `inf-inf`
                # and warns here instead. Silence it: a non-finite result is
                # caught and reported by name in `shapley_attribution`, so the
                # warning adds nothing to the error and only lands in an
                # operator's log beside a 422 that already explains itself.
                with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
                    phi = phi + weight * (
                        eval_formula(formula, vals_with) - eval_formula(formula, vals_without)
                    )

        shapley[player] = phi if array_input else float(phi[0])

    return shapley


def preload_forkserver_modules() -> None:
    """Tell the forkserver to import `pymc` once, instead of once per chain.

    Python 3.14 made `forkserver` the default start method on Linux. PyMC
    samples each chain in its own process, so on 3.14 every `pm.sample` pays
    for `import pymc` four times over — CI measured a 3.14 fit at 2-3x the 3.13
    time on identical package versions (PR #111, 2026-09-02), and with this
    preload at ~1.45x. Both Dockerfiles run 3.14, so without it the demo box
    and every Docker user paid that on every fit.

    `fork` would recover the rest, but Python moved away from it because fork
    in a multi-threaded parent can deadlock, and the API fits under
    `to_thread`. Preloading keeps forkserver and costs one call.

    Process-wide, and only read when the forkserver first starts, so this is
    called both from `warm_inference_imports` (the server's lifespan warm-up)
    and immediately before sampling, whichever comes first. `__main__` is
    CPython's own default preload and is kept. A no-op under `fork` (Linux
    <= 3.13, macOS ARM) and `spawn` (Windows). Never raises.
    """
    import multiprocessing

    try:
        # The second module hardens the numba compile cache inside the
        # forkserver, so every chain forked from it is hardened too. Without
        # it the chains still run correctly, with their cache turned off
        # (`compile_cache`, point 3).
        multiprocessing.set_forkserver_preload(
            ["__main__", "pymc", "breakdown.engine.compile_cache_preload"]
        )
    except Exception:  # pragma: no cover - diagnostics only
        logger.debug("forkserver preload could not be set", exc_info=True)


def warm_inference_imports() -> None:
    """Import the inference stack now, so the first fit doesn't pay for it.

    Deferring `pymc`/`arviz`/`pytensor` out of module scope moves ~27s (on a
    shared-CPU VM) off startup — but onto whoever clicks *Run analysis* first,
    which in a live demo is strictly worse than a slow boot. The server calls
    this on a background thread once it is already listening, so the cost lands
    in the gap between the page rendering and the first analysis.

    Safe to call repeatedly and from any thread: after the first call these are
    satisfied from `sys.modules`. Never raises — a failure here only means the
    first fit pays full price, and the fit itself will report the real error.
    """
    preload_forkserver_modules()
    try:
        import arviz  # noqa: F401
        import pymc  # noqa: F401
        import pytensor.tensor  # noqa: F401

        ensure_safe_compile_cache()
    except Exception:  # pragma: no cover - diagnostics only
        logger.debug("inference import warm-up failed; first fit will pay for it", exc_info=True)


def summarize_trace(trace: Any) -> pd.DataFrame:
    """ArviZ posterior summary (mean, sd, 95% HDI, diagnostics) for a trace."""
    import arviz as az

    return az.summary(trace, hdi_prob=0.95)


def _nuts_diagnostics(
    trace: Any, draws: int, chains: int, var_names: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Convergence diagnostics for a NUTS trace.

    `fit_quality` is "suspect" when divergences exceed 1% of total draws, any
    r_hat exceeds 1.05, or any bulk ESS falls below 100 — coarse thresholds
    that flag only fits whose credible intervals should not be trusted as-is.
    Nothing blocks on "suspect"; it is information, not an error.

    `var_names` is the set the sampler actually drew — `fit_metric` passes the
    model's free random variables (roadmap S25). On the marginalized path the
    recovered `trend` is an exact conditional draw given those parameters, so
    its "ESS" measures nothing the parameters' does not, and scoring ~700
    trend states also cost ~1.5s per daily fit. Deterministics (`beta`,
    `beta_raw`) are one-to-one functions of sampled variables and add nothing
    either. `kind="diagnostics"` skips the means and HDIs nobody reads here.
    """
    import arviz as az

    summary = az.summary(trace, var_names=var_names, kind="diagnostics")
    divergences = int(trace.sample_stats.diverging.sum())
    rhat_vals = summary["r_hat"].to_numpy(dtype=float)
    ess_vals = summary["ess_bulk"].to_numpy(dtype=float)
    # r_hat / ess are NaN on single-chain traces; missing values don't flag.
    max_rhat = float(np.nanmax(rhat_vals)) if np.isfinite(rhat_vals).any() else None
    min_ess_bulk = float(np.nanmin(ess_vals)) if np.isfinite(ess_vals).any() else None
    suspect = (
        divergences > 0.01 * (draws * chains)
        or (max_rhat is not None and max_rhat > 1.05)
        or (min_ess_bulk is not None and min_ess_bulk < 100)
    )
    return {
        "fit_quality": "suspect" if suspect else "ok",
        "method": "nuts",
        "divergences": divergences,
        "max_rhat": max_rhat,
        "min_ess_bulk": min_ess_bulk,
    }


# Share of exactly-zero observations in the fit window above which the
# Gaussian likelihood's misspecification is disclosed. A trigger for a
# disclosure, not a statistic: at a quarter of the window the fitted sigma is
# already substantially a compromise between the zero regime and the live one,
# posterior mass sits on negative values of a non-negative series, and the
# intervals mis-state everywhere — the real fix is a zero-inflated or count
# likelihood (roadmap S20); until it lands, the reader gets told.
_ZERO_INFLATION_SHARE = 0.25


def _zero_inflation_warnings(values: np.ndarray, target: str, grain: str) -> list:
    """Disclose a zero-inflated fit window (S20's cheap half).

    Keys on *exact* zeros: a seasonal business's off-season is written as
    literal 0.0 by the flow zero-fill contract, and a tiny-but-nonzero value
    is a different regime, not this one. NaN periods never reach a fit
    (`fit_metric` refuses them, roadmap 1.11), so they cannot dilute the share.
    """
    n = int(values.size)
    if n == 0:
        return []
    zeros = values == 0.0
    share = float(zeros.mean())
    if share < _ZERO_INFLATION_SHARE:
        return []
    longest = run = 0
    for z in zeros:
        run = run + 1 if z else 0
        longest = max(longest, run)
    msg = (
        f"'{target}' is exactly zero in {int(zeros.sum())} of {n} fitted {grain} "
        f"periods ({share:.0%}; longest run {longest}). The observation model is "
        "Gaussian, so this fit puts posterior mass on negative values and "
        "mis-states the variance in the periods that are real — read its "
        "intervals and components as approximate. A zero-inflated/count "
        "likelihood is roadmap S20; until it lands this warning is the "
        "disclosure (see docs/model.md)."
    )
    logger.warning(msg)
    return [msg]


# PSIS k-hat bands for a variational approximation (Yao et al., 2018, "Yes,
# but Did It Work?: Evaluating Variational Inference"; smoothing per Vehtari
# et al., 2024). k-hat is the shape parameter of a generalized Pareto fitted
# to the tail of the importance ratios p(theta, y) / q(theta): it says how
# heavy that tail is, i.e. how far the proposal q sits from the target p.
#
#   k <= 0.5   the ratios have finite variance; importance sampling — and so
#              the approximation it is diagnosing — is reliable.
#   0.5 < k    finite mean, infinite variance. Usable with care; convergence
#     <= 0.7   of any reweighting is slow and the approximation is visibly off.
#   k >  0.7   neither the variance nor (past k=1) the mean is finite. The
#              approximation cannot be trusted and cannot be *rescued* by
#              reweighting either; the only fix is a better posterior.
#
# The 0.7 bar is the conventional PSIS threshold. Three bands rather than one
# because 0.5-0.7 and >0.7 call for different things — "read the interval as
# approximate" versus "this interval is not evidence" — and collapsing them
# would either over- or under-warn.
#
# Nothing in the engine *acts* on these bands: k-hat is a disclosure on a
# sampler the caller chose on purpose, not a trigger. See `fit_metric`'s
# `inference_method` docstring for why.
_KHAT_GOOD = 0.5
_KHAT_UNUSABLE = 0.7

# Draws used for the k-hat estimate. ArviZ fits the Pareto to the largest
# `min(n/5, 3*sqrt(n))` ratios, so 1000 draws fit the tail on 95 points — the
# same order as the ArviZ/loo default — and cost ~0.2s after the (one-off,
# ~1.5s) graph compile, against a 1.4-6s ADVI fit on the demo trees. Nothing
# about the diagnostic scales with the tree, only with the model's latent count.
#
# 95 tail points is also what sets k-hat's own standard error (`_khat_se`), and
# that error is large: ~0.15 at k-hat = 0.5, which is most of the width of the
# 0.5-0.7 band. Buying it down is expensive — the tail grows as sqrt(n), so the
# error falls as n^(-1/4) and halving it costs 16x the draws — so S22 reports
# the error rather than spending against it. If that trade is ever revisited,
# it is this constant that moves.
_KHAT_DRAWS = 1000

# The weight of the prior ArviZ's `_gpdfit` puts on k = 0.5 (its `prior_k`,
# from Vehtari et al., 2024): the estimator returns `(M*k + 5) / (M + 10)` for a
# tail of M points. It shrinks the estimate toward 0.5 and, with it, the
# estimator's sampling variance — by the factor `(M / (M + 10))^2`. Read from
# the same place the estimate comes from, because a standard error computed for
# a different estimator is not this number's standard error.
_GPD_PRIOR_K = 10.0


def _khat_tail_len(log_ratios: np.ndarray) -> int:
    """How many of `log_ratios` ArviZ's `psislw` actually fits the Pareto to.

    Mirrors `arviz.stats.stats.psislw` / `_psislw`: the cut is the largest
    `ceil(min(n/5, 3*sqrt(n)))` ratios, floored at `log(tiny)` so a run of
    underflowed ratios cannot be counted as tail. It is recomputed here rather
    than assumed from `n` because that floor can bite, and a standard error
    quoted against the wrong sample size is a made-up number of exactly the
    kind rule 3 exists to keep out of a payload.
    """
    n = int(log_ratios.size)
    if n < 5:
        return 0
    cut = int(np.ceil(min(n / 5.0, 3.0 * n**0.5)))
    if cut >= n:
        return 0
    ordered = np.sort(log_ratios)
    cutoff = max(float(ordered[-cut - 1]), float(np.log(np.finfo(float).tiny)))
    return int((log_ratios > cutoff).sum())


def _khat_se(khat: float, log_ratios: np.ndarray) -> Optional[float]:
    """The Monte-Carlo standard error of one k-hat estimate (roadmap S22).

    k-hat is fitted to a finite tail of a finite sample, so it is an estimate
    with sampling error, and the whole argument for reporting it is that a
    number without a stated uncertainty is not evidence. The generalized
    Pareto shape parameter's MLE is asymptotically normal with variance
    `(1 + k)^2 / M` over a tail of M points (Smith, 1985; Hosking & Wallis,
    1987), and ArviZ's empirical-Bayes estimator shrinks toward 0.5 with prior
    weight `_GPD_PRIOR_K`, which scales that variance by `(M / (M + 10))^2`.
    So:

        se(k-hat) = (M / (M + 10)) * (1 + k-hat) / sqrt(M)

    Returns None — never a NaN, never a zero — when the asymptotics do not
    apply: the normal limit needs `k > -0.5`, and a tail of four points or
    fewer is what makes ArviZ give up on the shape parameter itself. A missing
    standard error is reported as missing; see `_khat_warning`, which says so
    rather than quoting the estimate as if it were exact.
    """
    if not np.isfinite(khat) or khat <= -0.5:
        return None
    m = _khat_tail_len(log_ratios)
    if m <= 4:
        return None
    se = (m / (m + _GPD_PRIOR_K)) * (1.0 + khat) / math.sqrt(m)
    return float(se) if np.isfinite(se) and se > 0 else None


def _khat_borderline(khat: Optional[float], se: Optional[float]) -> bool:
    """Is this k-hat closer to a band edge than to its own error?

    The bands are a verdict about whether the intervals are evidence, and an
    estimate that sits within one standard error of `_KHAT_GOOD` or
    `_KHAT_UNUSABLE` cannot support the one it landed in — the next draw of the
    same 1000 would plausibly land on the other side. The band still reported
    is the measured one (`khat_status` keeps meaning "which band the estimate
    is in", so no consumer's reading of it changes); this says separately that
    the estimate does not resolve it.
    """
    if khat is None or se is None:
        return False
    return min(abs(khat - _KHAT_GOOD), abs(khat - _KHAT_UNUSABLE)) < se


def _psis_khat(
    approx: Any, n_draws: int = _KHAT_DRAWS, random_seed: Optional[int] = None
) -> Tuple[Optional[float], Optional[float], str, Optional[str]]:
    """PSIS k-hat for a variational approximation (Yao et al., 2018).

    Treats the fitted `approx` as an importance-sampling proposal for the true
    posterior: draw theta from q, form the log ratios
    `log p(theta, y) - log q(theta)`, smooth their tail with a generalized
    Pareto, and return its shape parameter k-hat. Both terms are taken in the
    model's **unconstrained** space, where q actually lives — `sized_symbolic_logp`
    carries the change-of-variables Jacobian and `symbolic_logq` is the density
    of the same draws, so the ratio is a ratio of comparable densities. Working
    through PyMC's own symbolic machinery (rather than reconstructing the
    variational density by hand) is what makes this work unchanged for
    mean-field and full-rank: each family supplies its own `symbolic_logq`.

    Returns `(khat, khat_se, status, reason)`. `status` is one of `"ok"`,
    `"suspect"`, `"unusable"` (the three bands above) or `"unavailable"` — the
    last means the number could not be computed, and then `khat` is None and
    `reason` says why. `khat_se` is k-hat's own Monte-Carlo standard error
    (roadmap S22; see `_khat_se`), and is None when that error is not
    computable even though k-hat is — the two are withheld independently,
    because "checked, with an error we cannot state" and "not checked" are
    different facts. Never returns a non-finite k-hat or standard error: a NaN
    rendered as a number is worse than no number, and it would reach an
    encoder (rule 3).
    """
    import arviz as az
    import pytensor.tensor as pt
    from pymc.pytensorf import compile, find_rng_nodes, reseed_rngs

    size = pt.iscalar("khat_draws")
    logp, logq = approx.set_size_and_deterministic(
        [approx.sized_symbolic_logp, approx.symbolic_logq], size, 0
    )
    ratio_fn = compile([size], [logp, logq])
    if random_seed is not None:
        reseed_rngs(find_rng_nodes([logp, logq]), random_seed)
    log_p, log_q = ratio_fn(int(n_draws))

    log_ratios = np.asarray(log_p, dtype=float) - np.asarray(log_q, dtype=float)
    finite = np.isfinite(log_ratios)
    n_finite = int(finite.sum())
    # A ratio is non-finite when a draw lands where the model's logp is -inf
    # (outside a constrained support the transform did not cover) or where q
    # underflows. A handful is noise; a large share means the Pareto tail
    # would be fitted to whatever survived, which is a different quantity.
    if n_finite < 100 or n_finite < 0.9 * log_ratios.size:
        return (
            None,
            None,
            "unavailable",
            f"only {n_finite} of {log_ratios.size} log importance ratios were finite",
        )
    centered = log_ratios[finite]
    centered = centered - centered.max()
    _, khat = az.psislw(centered.reshape(1, -1))
    k = float(np.asarray(khat).ravel()[0])
    if not np.isfinite(k):
        return None, None, "unavailable", "the generalized Pareto fit returned a non-finite shape"
    se = _khat_se(k, centered)
    if k <= _KHAT_GOOD:
        return k, se, "ok", None
    if k <= _KHAT_UNUSABLE:
        return k, se, "suspect", None
    return k, se, "unusable", None


def cached_fit_is_usable(fit: Any, inference_method: str) -> bool:
    """May a cached fit stand in for one the caller asked to run with `inference_method`?

    Only upward. A cached NUTS fit answers a request for `"advi"` — it is the
    exact posterior the approximation is approximating, and reusing it costs
    nothing. A cached approximation does **not** answer a request for NUTS:
    `traces` is shared by every viewer of a process, so one colleague's
    deliberate `?inference_method=advi` triage run would otherwise silently
    decide the sampler behind everybody else's default analysis of the same
    window, with the payload reporting a method nobody chose.

    Imported by both `run_rca` and `run_scenario` so the policy cannot drift
    between them. It is the read-side twin of `_fit_rank` in
    `breakdown/api/main.py`, which orders the same two methods for the same
    reason on the write side.
    """
    if inference_method == "nuts":
        return getattr(fit, "inference_method", None) == "nuts"
    return True


def _khat_figure(khat: float, se: Optional[float]) -> str:
    """`k-hat = 0.68 +/- 0.15`, or the same number with its error named absent.

    Every sentence that quotes a k-hat quotes it through here, so the estimate
    and its uncertainty cannot come apart in one message and not another
    (roadmap S22). A missing standard error is stated, never elided: "0.68"
    with nothing after it reads as an exact number, which is the reading S22
    exists to stop.
    """
    if se is None:
        return f"PSIS k-hat = {khat:.2f} (its own Monte-Carlo error could not be estimated)"
    return f"PSIS k-hat = {khat:.2f} +/- {se:.2f} (one Monte-Carlo standard error)"


def _khat_borderline_clause(khat: float, se: float) -> str:
    """The sentence a k-hat that cannot resolve its own band travels with.

    Names every band the estimate reaches, not just the nearer one. The
    `suspect` band is 0.2 wide and the standard error is often ~0.15, so a
    k-hat inside it can be within one error of *both* edges — and reporting
    only the closer one would understate exactly the uncertainty this sentence
    exists to state.
    """
    near_good = abs(khat - _KHAT_GOOD) < se
    near_unusable = abs(khat - _KHAT_UNUSABLE) < se
    if near_good and near_unusable:
        reach = (
            f"That is within one such error of both band edges ({_KHAT_GOOD} and "
            f"{_KHAT_UNUSABLE}), so this estimate does not separate 'ok', 'suspect' and "
            "'unusable' from each other at all"
        )
    elif near_good:
        reach = (
            f"That is closer to the {_KHAT_GOOD} band edge than to its own error, so this "
            "estimate does not separate 'ok' from 'suspect'"
        )
    else:
        reach = (
            f"That is closer to the {_KHAT_UNUSABLE} band edge than to its own error, so this "
            "estimate does not separate 'suspect' from 'unusable'"
        )
    return (
        f"{reach}: k-hat is fitted to the tail of {_KHAT_DRAWS} sampled importance ratios, and "
        f"another {_KHAT_DRAWS} would plausibly land on the other side of the edge. Read the "
        "band as unresolved rather than as the side it happened to fall on, and use a NUTS fit "
        "for anything that turns on which side it is."
    )


def _khat_warning(
    target: str,
    method: str,
    khat: Optional[float],
    se: Optional[float],
    status: str,
    borderline: bool,
    reason: Optional[str],
) -> str:
    """The one self-contained sentence a k-hat verdict travels with.

    One sentence rather than a list, still: every consumer (the UI's warning
    block, the MCP payload, the exported report) renders `khat_warnings`
    verbatim, so a k-hat's uncertainty belongs *inside* the sentence that
    quotes the k-hat rather than in a second entry that some surface might
    show without the first.
    """
    # A None k-hat cannot reach the other branches by construction — every
    # other status carries a number — but the check is a branch rather than an
    # assert, because `python -O` drops asserts and this function's output is a
    # sentence a reader acts on.
    if status == "unavailable" or khat is None:
        return (
            f"The approximation quality of the {method} fit for '{target}' could not be "
            f"checked: {reason}. That is an unchecked fit, not a clean one — its intervals "
            "carry no evidence either way (see docs/model.md)."
        )
    figure = _khat_figure(khat, se)
    tail = f" {_khat_borderline_clause(khat, se)}" if borderline and se is not None else ""
    if status == "ok":
        # Reached only when the estimate is borderline: an `ok` k-hat clear of
        # the 0.5 edge says nothing, and silence is the right render there.
        return (
            f"The {method} approximation for '{target}' has {figure}, inside the good band "
            f"(<= {_KHAT_GOOD}).{tail}"
        )
    if status == "suspect":
        return (
            f"The {method} approximation for '{target}' has {figure}, above {_KHAT_GOOD}: "
            "the importance ratios against the true posterior have no "
            "finite variance, so this fit sits measurably away from the posterior it "
            "approximates. Read its intervals as approximate, and confirm anything "
            f"load-bearing with a NUTS fit (see docs/model.md).{tail}"
        )
    return (
        f"The {method} approximation for '{target}' has {figure}, above {_KHAT_UNUSABLE}: "
        "the importance ratios against the true posterior have "
        "neither finite variance nor a usable mean, so the approximation is not close to "
        "the posterior and cannot be corrected by reweighting. Its credible intervals are "
        "not evidence about the width of the real ones. This fit ran a variational "
        "approximation because one was asked for; drop `inference_method=advi` to get "
        "the NUTS default, or re-fit this node alone with "
        f"POST /analyze/{target}?inference_method=nuts.{tail}"
    )


def _advi_diagnostics(
    approx: Any,
    method: str = "advi",
    target: str = "",
    random_seed: Optional[int] = None,
    khat_draws: int = _KHAT_DRAWS,
) -> Dict[str, Any]:
    """Diagnostics for a variational (ADVI-family) fit: the optimizer, and the
    approximation.

    Two independent checks, because they answer different questions and this
    used to report only the first:

    - **`elbo_drop` / the ELBO check** — did the *optimizer* stop? Compares the
      mean loss (−ELBO) of the last 10% of iterations against the preceding
      10%: if the loss is still moving by more than half its recent noise
      level, the optimization had not converged. `elbo_drop` (mean(prev) −
      mean(last)) is positive while the loss is still falling. This says
      nothing about how close the converged approximation is to the posterior
      — a well-converged bad approximation passes it, which is exactly what
      S1's benchmark measured on real nodes.
    - **`khat` / the PSIS check** — how far is the *approximation* from the
      posterior? See `_psis_khat`. This is roadmap S2, and it is the check
      that decides whether the intervals mean anything.

    `fit_quality` is "suspect" when either check fails: the field is a gate
    ("do not trust this fit as-is"), and every consumer already branches on
    its two values, so the k-hat verdict rides that channel rather than
    opening a parallel one. `khat` and `khat_status` are the evidence beside
    it, the way `max_rhat` / `divergences` / `min_ess_bulk` are for NUTS. A
    k-hat that could not be computed (`khat_status: "unavailable"`) does not
    flip `fit_quality`: an unchecked fit is not a failed one, and saying so is
    the honest reading — but it does carry the warning that says it is
    unchecked, because silence there reads as "no problems found".

    Roadmap **S22** adds k-hat's own error beside it: `khat_se` is the
    Monte-Carlo standard error of the estimate, and `khat_borderline` says the
    estimate sits within one of those standard errors of a band edge.
    `khat_status` keeps meaning exactly what it meant — which band the point
    estimate is in — so nothing downstream has to reinterpret it; the new flag
    is what says the band is not resolved. It **does** flip `fit_quality`,
    including from an `ok` k-hat: the gate's question is whether this fit can
    be trusted as-is, and an approximation the check cannot distinguish from
    the `suspect` band has not answered it. That is the conservative direction
    and the only one available — the alternative is publishing a clean bill
    the measurement does not support.
    """
    hist = np.asarray(approx.hist, dtype=float)
    w = len(hist) // 10
    if w < 1:
        elbo_drop, elbo_suspect = None, True
    else:
        last, prev = hist[-w:], hist[-2 * w : -w]
        elbo_drop = float(prev.mean() - last.mean())
        elbo_suspect = bool(abs(last.mean() - prev.mean()) > 0.5 * last.std())

    try:
        khat, khat_se, khat_status, khat_reason = _psis_khat(
            approx, n_draws=khat_draws, random_seed=random_seed
        )
    except Exception as e:  # pragma: no cover - defensive: a PyMC API change
        khat, khat_se, khat_status, khat_reason = (
            None,
            None,
            "unavailable",
            f"{type(e).__name__}: {e}",
        )
        logger.warning("PSIS k-hat could not be computed for '%s': %s", target, e)

    borderline = _khat_borderline(khat, khat_se)
    diagnostics: Dict[str, Any] = {
        "fit_quality": "suspect"
        if (elbo_suspect or borderline or khat_status in ("suspect", "unusable"))
        else "ok",
        "method": method,
        "elbo_drop": elbo_drop,
        "khat": khat,
        "khat_se": khat_se,
        "khat_status": khat_status,
        "khat_borderline": borderline,
    }
    if khat_status != "ok" or borderline:
        msg = _khat_warning(target, method, khat, khat_se, khat_status, borderline, khat_reason)
        logger.warning(msg)
        diagnostics["khat_warnings"] = [msg]
    return diagnostics


def _shown_dates(dates: pd.DatetimeIndex, k: int = 5) -> str:
    return ", ".join(str(d.date()) for d in dates[:k]) + (", …" if len(dates) > k else "")


def _validate_columns(data: pd.DataFrame, cols: List[str]) -> None:
    """Refuse a fit frame the model cannot train on, naming what is wrong.

    A `NaN` is **not** refused here any more (roadmap S21). It is an
    undefined period — a rate whose denominator was legitimately zero — and
    the fit conditions on the periods that have a value instead
    (`_observation_mask`). An infinity is a different thing: no metric is
    infinite, so a `±inf` is a broken value from upstream (a division the
    source did without `NULLIF`), and treating it as merely missing would
    pass a defect off as a fact about the world (rule 1). It is refused, by
    column and date.
    """
    missing = [c for c in cols if c not in data.columns]
    if missing:
        raise ValueError(f"Columns missing from data: {missing}")
    detail = []
    for c in cols:
        vals = data[c].to_numpy(dtype=float)
        bad = np.isinf(vals)
        if not bad.any():
            continue
        when = (
            f" ({_shown_dates(pd.DatetimeIndex(data.loc[bad, 'date']))})" if "date" in data else ""
        )
        detail.append(f"'{c}' on {int(bad.sum())} period(s){when}")
    if detail:
        raise ValueError(
            "Cannot fit over infinite values: "
            + "; ".join(detail)
            + ". No metric is infinite, so this is a value the source computed "
            "wrongly — usually a ratio divided by a zero without `NULLIF`, which "
            "should have been undefined (NULL). Fix it at the source; an "
            "undefined period is fitted through, an infinite one is not a value."
        )


#: Roadmap S21. The largest share of a fit window's periods that may be
#: unobserved (undefined in the target, or in a parent the period's regression
#: needs) before the fit is refused rather than fitted through.
#:
#: Not a statistical bound. Measured 2026-11-24 on a planted world (120 daily
#: periods, `y = 0.5 x + level + noise`, 12 seeds per share, NUTS), with the
#: undefined periods placed at random and, separately, concentrated where the
#: level is low (a quiet week is the likelier zero-denominator week): the
#: coefficient's 95% interval covered the planted 0.5 in 10-11 of 12 fits at
#: every share from 0% to 60% (10 of 12 fully observed — the small-sample
#: baseline), with no bias beyond 0.02 and its width growing from 0.28 to
#: 0.35. At 75% it still covered 10 and 9 of 12, width 0.41, with divergences
#: rising (12 across the 12 fits, against none fully observed). So the
#: posterior stays honest well past the line; the line is where the
#: *question* changes. The model keeps one
#: latent level state per period, so beyond half the states are informed by
#: the prior walk more than by an observation of their own, and the RCA
#: trend delta reads those states. And a series undefined in most periods
#: at its grain is a sparse event series at that grain — the same metric one
#: grain coarser is defined, and is the model to fit. Half is where both of
#: those become the normal case rather than the exception; it is the
#: `_MEAN_SCALED_MAX_ZERO_SHARE` line for the same reason (a series that is
#: mostly not what the model describes).
MAX_UNOBSERVED_SHARE = 0.5

#: Unobserved dates a payload lists before saying how many more there were.
#: The count and the per-series split are always exact.
_UNOBSERVED_DATES_SHOWN = 20


def _observation_mask(
    defn: MetricDefinition,
    target: str,
    parents: List[str],
    data: pd.DataFrame,
) -> Tuple[np.ndarray, Dict[str, int]]:
    """Roadmap S21: which fitted periods are observed, and why the rest are not.

    Returns `(observed, by_series)`: `observed` is one boolean per period the
    fit trains on — after the lag trim, aligned with `_prepare_series`'s `y`
    — and `by_series` counts, per series, the periods it made unobserved
    (`{name: n}`, only series with any). A period can be counted under more
    than one series; the union is `~observed`.

    A period is **unobserved** when the value its likelihood term needs does
    not exist:

    - the **target** is undefined there — the case S21 is for: a rate whose
      denominator was zero has no value, and is a missing observation of the
      latent level, which keeps its state;
    - a **parent** is undefined there, read at its lag — the policy for
      parents, and a decision rather than a consequence. The regression is
      conditional on the parents: `y[t] = ... + x[t] beta + eps`. At a period
      with no `x[t]` the mean function has no value, so the period carries no
      observation *of this model*, and the child's own value there is set
      aside (it still has its row; the level still has its state). The two
      alternatives were worse: refusing costs the child its whole posterior
      for a gap in somebody else's series, and imputing `x[t]` invents a
      regressor value the posterior would not know to widen for (rule 1).
      Setting the period aside discards information and invents none, and
      `by_series` names the parent, so the reader can see whose gap it was.
    - for a **formula** node, the residual `target - formula(parents)` is
      not finite even though every input is defined (a zero denominator
      inside the formula): `by_series["<formula>"]`. The identity has no
      value there, which is the same fact.

    No other value is ever treated as unobserved: an infinity is refused by
    `_validate_columns` before this runs.
    """
    lags = defn.lags
    max_lag = max(lags.values(), default=0)
    n = max(len(data) - max_lag, 0)
    unobserved = np.zeros(n, dtype=bool)
    by_series: Dict[str, int] = {}
    columns = [(target, data[target].to_numpy(dtype=float)[max_lag:])]
    shifted = {p: data[p].shift(lags.get(p, 0)).to_numpy(dtype=float)[max_lag:] for p in parents}
    columns += list(shifted.items())
    for name, vals in columns:
        bad = np.isnan(vals)
        if bad.any():
            by_series[name] = int(bad.sum())
            unobserved |= bad
    if defn.formula and parents and n:
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            residual = columns[0][1] - eval_formula(defn.formula, shifted)
        bad = ~np.isfinite(residual) & ~unobserved
        if bad.any():
            by_series["<formula>"] = int(bad.sum())
            unobserved |= bad
    return ~unobserved, by_series


def _unobserved_record(
    target: str,
    grain: str,
    dates: pd.DatetimeIndex,
    observed: np.ndarray,
    by_series: Dict[str, int],
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """The disclosure for a fit that ran through unobserved periods.

    `(None, [])` on a fully observed fit. Otherwise the block every surface
    copies — counts, the share, which series made which many periods
    unobserved, and the dates (the first `_UNOBSERVED_DATES_SHOWN`, with
    `dates_truncated` saying whether that is all of them) — and one sentence
    of prose for the `unobserved_warnings` channel. Sized by the tree and that
    cap, never by the loaded window (rule 2's reasoning: this rides on every
    RCA node and every MCP payload).
    """
    n_periods = int(len(observed))
    n_unobserved = int((~observed).sum())
    if not n_unobserved:
        return None, []
    missing = pd.DatetimeIndex(dates)[~observed]
    share = n_unobserved / n_periods
    record = {
        "n_unobserved": n_unobserved,
        "share": share,
        "by_series": dict(by_series),
        "dates": [str(d.date()) for d in missing[:_UNOBSERVED_DATES_SHOWN]],
        "dates_truncated": n_unobserved > _UNOBSERVED_DATES_SHOWN,
    }
    whose = "; ".join(
        f"'{name}' undefined on {k}" if name != "<formula>" else f"the formula not finite on {k}"
        for name, k in by_series.items()
    )
    msg = (
        f"'{target}' was fitted on {n_periods - n_unobserved} observed of {n_periods} "
        f"{grain} periods ({share:.0%} unobserved: {whose}; {_shown_dates(missing)}). "
        "The model's level keeps a state at every period and its likelihood skips "
        "the ones with no value, so nothing was imputed and no period was re-dated; "
        "its intervals are wider where the series is dark, and its posterior "
        "predictive check covers the observed periods only (see docs/model.md)."
    )
    return record, [msg]


def _enforce_unobserved_share(
    target: str,
    grain: str,
    dates: pd.DatetimeIndex,
    observed: np.ndarray,
    by_series: Dict[str, int],
) -> None:
    """Refuse a fit more than `MAX_UNOBSERVED_SHARE` unobserved, with the remedy."""
    n_periods = len(observed)
    n_unobserved = int((~observed).sum())
    if not n_periods or n_unobserved / n_periods <= MAX_UNOBSERVED_SHARE:
        return
    whose = "; ".join(f"'{name}' on {k}" for name, k in by_series.items())
    raise ValueError(
        f"'{target}' is undefined on {n_unobserved} of its {n_periods} fitted {grain} "
        f"periods ({n_unobserved / n_periods:.0%}; {whose}; "
        f"{_shown_dates(pd.DatetimeIndex(dates)[~observed])}), more than the "
        f"{MAX_UNOBSERVED_SHARE:.0%} a fit runs through. Beyond that most of the "
        "model's level is interpolated rather than observed, and a series that "
        f"has no value in most {grain}s is a sparser series than its grain: "
        "declare it one grain coarser, where its periods are defined, or narrow "
        "the window to the stretch where it is."
    )


def _normalize(series: pd.Series, level: Optional[float] = None) -> Tuple[np.ndarray, float, float]:
    """Z-score `series`, refusing one with no variance to divide by.

    The refusal is `effectively_constant`, not `std == 0` (grill 2026-10-05
    H1): a series held at 4.99 has a std of ~1e-15, and dividing by that
    returns a column of rounding noise and a `std` every later `beta / scale`
    and `* y_std` inherits. `level` is passed through for a series whose own
    magnitude is not its scale (the formula residual).
    """
    if effectively_constant(series.values, level=level):
        raise ValueError(f"Column '{series.name}' has zero variance — cannot normalize.")
    mean = series.mean()
    std = series.std()
    return (series.values - mean) / std, float(mean), float(std)


# Roadmap S4. Triggers for a *disclosure*, not statistics — the same status as
# `_ZERO_INFLATION_SHARE` and the k-hat bands, and read the same way.
#
# Two bands rather than one trip-wire, for the reason k-hat has three: "the
# split is softer than the sum" and "the split is not a measured quantity at
# all" ask different things of a reader, and a single threshold either cries
# wolf at the first or stays silent through the second. The demo tree is the
# case that decided it — its deliberately collinear pair measures |r| = 0.86
# over the window an RCA fits it on, which a 0.9 bar would have passed in
# silence while the split of that node's gap moved 1.6 points across numeric
# stacks from the same seed.
#
#   |r| >= 0.7   moderate. The applied convention for where collinearity
#                begins to distort coefficient estimation (Dormann et al.,
#                2013). Their combined effect is still the sound number; the
#                division of it between them is the soft one.
#   |r| >= 0.9   high. >= 81% shared variance — the split is not measured,
#                and reading either parent on its own is the mistake.
#
#   VIF >= 5     moderate, VIF >= 10 high: the conventional pair of bars
#                (Kutner et al., 2004; Sheather, 2009), i.e. a parent 80% /
#                90% explained by its siblings *jointly*. Deliberately looser
#                than the pairwise bands convert to (0.7 and 0.9 are VIF 1.96
#                and 5.26) because VIF is a joint quantity over k-1
#                regressors: more parents raise it for honest reasons, and
#                the pairwise bar applied to it would flag every wide node.
#                Computed only for three or more parents — with exactly two,
#                VIF is identically 1 / (1 - r^2), so it would restate the
#                pairwise finding as a second, more obscure number.
#
# The two channels catch different shapes. A pairwise r cannot see `x3 ~ x1 +
# x2` (every pair modest, the triple degenerate); a VIF cannot say *which*
# parents to look at. Report both, and name names either way.
_COLLINEAR_R_MODERATE = 0.7
_COLLINEAR_R_HIGH = 0.9
_COLLINEAR_VIF_MODERATE = 5.0
_COLLINEAR_VIF_HIGH = 10.0


def _collinearity_diagnostic(
    X: Optional[np.ndarray],
    parents: List[str],
    target: str,
    grain: str,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Roadmap S4: name the parents whose *split* of credit is unstable.

    Correlated regressors leave the likelihood almost flat along a ridge: the
    data pins their **sum** and says little about the **split** — and the split
    is exactly what RCA reports per parent. Since S2 made NUTS the default the
    posterior is honest about that (a wide interval on each parent, a narrow
    one on their total), but nothing said *which two parents* the width came
    from, or that reading them separately is the mistake. This does.

    A note on principle, because it looks like an exception and is not. This
    project reports relationships as posteriors, never as Pearson r — but this
    is not a relationship. It is a property of the **design matrix** the fit
    was handed: a description of the regressors' co-movement over the fitted
    periods, with no inferential claim, no null hypothesis and no p-value
    attached. Nothing here is an estimate of anything in the world; it is a
    statement about what the data can and cannot separate.

    Runs on `X` as the model sees it — the z-scored, lag-shifted, trimmed
    columns in `list(dag.predecessors(target))` order, so a lagged parent is
    correlated at its lag rather than contemporaneously.

    Returns `(block, warnings)`:

    - `block["status"]` is `"ok"` (checked, nothing crossed a band),
      `"moderate"`, `"high"` (the worst band any pair or parent reached), or
      `"unavailable"` (the check could not run, which is not the same as
      clean — rule 3). `None` for a node with nothing to check: a formula
      node, or fewer than two regressors, where there is no split to be
      unstable.
    - `block["pairs"]` / `block["vif"]` carry only what was flagged, worst
      first, each with its own band; `block["max_abs_correlation"]` is always
      present on a computed check so `"ok"` is evidence rather than an
      assertion.
    - `warnings` is the self-contained prose that rides the payload, one
      string per finding, the way `sign_warnings` does.
    """
    if X is None or len(parents) < 2 or X.ndim != 2 or X.shape[1] != len(parents):
        return None, []

    n, k = X.shape
    # Rule 3, at the top: a design matrix with a non-finite or constant column
    # gives a 0/0 correlation. Withhold the whole check under a named status
    # with the reason rather than emitting NaN or, worse, a zero that reads as
    # "these parents are unrelated".
    if not np.isfinite(X).all():
        bad = [p for i, p in enumerate(parents) if not np.isfinite(X[:, i]).all()]
        reason = f"non-finite values in the fitted regressor(s) {bad}"
    elif any(flat := [effectively_constant(X[:, i]) for i in range(k)]):
        bad = [p for p, is_flat in zip(parents, flat) if is_flat]
        reason = f"zero or non-finite variance in the fitted regressor(s) {bad}"
    else:
        reason = ""
    if reason:
        msg = (
            f"The parents of '{target}' could not be checked for collinearity: {reason}. "
            "That is an unchecked design, not a clean one — if two of these parents "
            "restate each other, the per-parent split of this node's gap is arbitrary "
            "and nothing here will say so (see docs/model.md)."
        )
        logger.warning(msg)
        return (
            {
                "status": "unavailable",
                "max_abs_correlation": None,
                "pairs": [],
                "vif": [],
                "reason": reason,
            },
            [msg],
        )

    corr = np.corrcoef(X, rowvar=False)
    if not np.isfinite(corr).all():
        reason = "the correlation matrix of the fitted regressors is not finite"
        msg = (
            f"The parents of '{target}' could not be checked for collinearity: {reason}. "
            "That is an unchecked design, not a clean one (see docs/model.md)."
        )
        logger.warning(msg)
        return (
            {
                "status": "unavailable",
                "max_abs_correlation": None,
                "pairs": [],
                "vif": [],
                "reason": reason,
            },
            [msg],
        )

    warnings: List[str] = []
    pairs: List[Dict[str, Any]] = []
    max_abs = 0.0
    for i, j in combinations(range(k), 2):
        r = float(corr[i, j])
        max_abs = max(max_abs, abs(r))
        if abs(r) < _COLLINEAR_R_MODERATE:
            continue
        band = "high" if abs(r) >= _COLLINEAR_R_HIGH else "moderate"
        pairs.append({"parents": [parents[i], parents[j]], "correlation": r, "status": band})
        head = (
            f"Parents '{parents[i]}' and '{parents[j]}' on '{target}' "
            f"{'are near-collinear' if band == 'high' else 'move largely together'} over the "
            f"{n} fitted {grain} periods (correlation {r:+.3f}). "
        )
        if band == "high":
            msg = head + (
                "The data determines their combined effect much better than the division "
                "of it between them, so each one's coefficient, contribution and share of "
                "the gap is the least stable number in this node's result — the pair's "
                "total is the quantity to read, and the split can move by points on a "
                "different numerical stack without the total moving at all. The fix is in "
                "the tree, not the fit: merge the two, drop one, or redefine one so it is "
                "not a restatement of the other (see docs/model.md)."
            )
        else:
            msg = head + (
                "The data determines their combined effect better than the division of it "
                "between them, so the pair's total is the sound number here and the split "
                "between them is the soft one. Read the two as one cause and do not rank "
                "them against each other on a small difference in share — that ordering "
                "is the part this fit does not pin down (see docs/model.md)."
            )
        warnings.append(msg)
        logger.warning(msg)
    pairs.sort(key=lambda p: -abs(p["correlation"]))

    # VIF needs one regression per parent on the other k-1, so it needs more
    # rows than columns to mean anything; below that every R^2 is 1 by
    # construction. `MIN_FIT_PERIODS` makes this unreachable on any real fit,
    # but the check is cheap and the alternative is publishing VIF = inf as a
    # finding about the parents rather than about the row count.
    vif: List[Dict[str, Any]] = []
    if k >= 3 and n >= k + 2:
        for i, p in enumerate(parents):
            others = np.column_stack([np.ones(n), np.delete(X, i, axis=1)])
            coef, *_ = np.linalg.lstsq(others, X[:, i], rcond=None)
            resid = X[:, i] - others @ coef
            ss_res = float(np.sum(resid**2))
            ss_tot = float(np.sum((X[:, i] - X[:, i].mean()) ** 2))
            r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else float("nan")
            if not math.isfinite(r2) or r2 >= 1.0 - 1e-12:
                # Exactly (or numerically exactly) a linear combination of the
                # others: VIF is unbounded. Rule 3 — withhold the number under
                # its own status rather than emit `inf`, and keep the finding,
                # which is the strongest one this function can make.
                vif.append({"parent": p, "vif": None, "status": "unbounded"})
                msg = (
                    f"Parent '{p}' on '{target}' is an exact linear combination of the "
                    f"other parents over the {n} fitted {grain} periods, so its own "
                    "coefficient is not identified at all and the split of this node's "
                    "gap among those parents is arbitrary — only their combined effect "
                    "is a real quantity. Remove the redundant parent or redefine it "
                    "(see docs/model.md)."
                )
                warnings.append(msg)
                logger.warning(msg)
                continue
            v = 1.0 / (1.0 - r2)
            if v < _COLLINEAR_VIF_MODERATE:
                continue
            band = "high" if v >= _COLLINEAR_VIF_HIGH else "moderate"
            vif.append({"parent": p, "vif": float(v), "status": band})
            msg = (
                f"Parent '{p}' on '{target}' is {r2:.0%} explained by its sibling parents "
                f"over the {n} fitted {grain} periods (VIF {v:.1f}). "
                + (
                    "Little of its movement is its own, so the share of the gap this node "
                    "hands it is largely a choice among the correlated group rather than a "
                    "measured split. Read the group's combined contribution and treat the "
                    "per-parent numbers inside it as interchangeable"
                    if band == "high"
                    else "Much of its movement is shared with them, so its own share of the "
                    "gap is softer than the group's combined contribution — read the group "
                    "together before acting on any one member's number"
                )
                + " (see docs/model.md)."
            )
            warnings.append(msg)
            logger.warning(msg)
        vif.sort(key=lambda e: (e["vif"] is not None, -(e["vif"] or 0.0)))

    worst = "ok"
    for band in [e["status"] for e in pairs] + [e["status"] for e in vif]:
        # `unbounded` is the strongest VIF finding there is, so it ranks as
        # `high` at the node level rather than as a fourth node status nothing
        # downstream would know how to render.
        if band in ("high", "unbounded"):
            worst = "high"
            break
        worst = "moderate"

    block = {
        "status": worst,
        "max_abs_correlation": float(max_abs),
        "pairs": pairs,
        "vif": vif,
        "reason": None,
    }
    return block, warnings


# Roadmap S3. Triggers for a *disclosure*, not statistics — the same status as
# the k-hat bands and `_COLLINEAR_R_*`, and read the same way.
#
# A posterior predictive p-value is the probability, under the fitted model,
# of replicating data at least as extreme as what was observed on some test
# statistic (Gelman et al., 2020; Gabry et al., 2019). It is deliberately
# *not* a frequentist tail probability against a null: there is no null here
# and nothing is being rejected. It asks one question — could this model have
# produced this series? — and the bands below are where the answer stops being
# "yes".
#
# Reported two-sided, as `2 * min(p, 1 - p)`, because both tails are findings:
# a residual spread the model never replicates and one it always overshoots
# are both misspecification, and a one-sided bar would report the first and
# miss the second.
#
#   p_2s < 0.10  moderate. The observed series sits outside the central 90% of
#                what the fitted model generates on this statistic. Worth
#                saying; not on its own a reason to disbelieve the node.
#   p_2s < 0.02  severe. Outside the central 98%. On a check the model is
#                being graded against its own replicates, this is the model
#                failing to generate its own data.
#
# The bands are wider than the conventional 0.05/0.01 for a reason this
# engine's shape forces: four statistics are reported per node, so a node with
# four independent honest checks crosses a 0.05 bar 19% of the time by chance
# alone. These are disclosure triggers on a payload a reader scans, not
# hypothesis tests, and the cost of spraying is that the ones that matter stop
# being read.
_PPC_P_MODERATE = 0.10
_PPC_P_SEVERE = 0.02

#: Which PPC verdicts move `fit_quality`, written as a predicate rather than
#: an inline comparison so the policy is greppable and directly testable.
#:
#: Only `severe`. The roadmap row asked S3 to surface through the
#: `fit_quality` channel, and for the strong band that is right: a model that
#: cannot generate its own data is not a fit whose intervals mean what they
#: say, which is exactly what the two-valued gate is for. `moderate` stays out
#: of it — four statistics per node cross that band often enough on honest
#: fits that wiring it to the gate would make `suspect` the common verdict and
#: drain it of meaning, the same spray argument that set the bands wide in the
#: first place. `unavailable` stays out for the reason S22 kept k-hat's
#: borderline band out: an unchecked model is not a failed one.
_PPC_GATING_STATUSES = ("severe",)


def _ppc_moves_fit_quality(status: Optional[str]) -> bool:
    """Whether a PPC verdict flips `fit_quality` to "suspect"."""
    return status in _PPC_GATING_STATUSES


#: Posterior draws used for the replicated series. The p-value's own Monte
#: Carlo error is ~sqrt(p(1-p)/n): at n = 500 and p = 0.02 that is 0.006, so a
#: `severe` verdict is separated from its band edge by three of its own
#: standard errors. More draws buy accuracy this diagnostic cannot use — the
#: bands are conventions, not measurements (cf. S22, which had to publish
#: k-hat's error precisely because 0.5 and 0.7 *are* the finding there).
_PPC_DRAWS = 500


def _ppc_test_statistics(y: np.ndarray, mu: np.ndarray) -> Dict[str, float]:
    """The four test statistics S3 scores, for one series against one `mu`.

    Chosen by measurement, and the omission is the load-bearing part. The
    obvious candidate — the standard deviation of the series — is **vacuous
    here** and is deliberately absent: `_prepare_series` z-scores `y` and
    `sigma_obs` is free, so the replicated spread matches the observed spread
    by construction. Measured across a well-specified world, a t(3) world and
    a Poisson-count world it returned p = 0.479 / 0.499 / 0.521 — a number
    that cannot fail is worse than no number, because it reads as a check that
    passed. The same argument retires `resid_sd` (0.511 / 0.526 / 0.482).

    What survives measures something the local-level trend cannot absorb:

    - `min` / `max`: the extremes of the series. A non-negative quantity fitted
      Gaussian is caught here and nowhere else (the Poisson world returns
      p = 0.000 on `min`), which makes this check a real version of what S20's
      zero-share heuristic only approximates.
    - `resid_max`: the largest single residual. Heavy tails live here
      (p = 0.020 on the t(3) world, against 0.094 well-specified).
    - `resid_acf1`: lag-1 autocorrelation of the residuals — structure the
      mean function left behind, which is the check a local-level model most
      needs and the one that will speak when S8's momentum case is real.
    """
    resid = y - mu
    denom = float(np.sum(resid * resid))
    return {
        "min": float(np.min(y)),
        "max": float(np.max(y)),
        "resid_max": float(np.max(np.abs(resid))),
        # Undefined for an all-zero residual vector; 0.0 is the right reading
        # (no leftover structure) and cannot be reached by a real fit anyway.
        "resid_acf1": (float(np.sum(resid[1:] * resid[:-1]) / denom) if denom > 0 else 0.0),
    }


def _ppc_diagnostic(
    y: np.ndarray,
    y_rep: Optional[np.ndarray],
    mu: Optional[np.ndarray],
    target: str,
    grain: str,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Roadmap S3: could the fitted model have generated the series it was fitted on?

    Convergence diagnostics (r-hat, ESS, divergences) say the sampler explored
    the posterior; k-hat (S2) says a variational approximation is close to it.
    Neither asks whether the *model* is right, and a badly misspecified node
    passes both in silence as long as it converges — §3.2 #5 of the white
    paper. This asks, by simulating replicated series from the posterior and
    comparing four test statistics against the observed ones.

    `y_rep` is `(n_draws, n_periods)` replicated observations; `mu` the
    matching `(n_draws, n_periods)` mean function, so the residual statistics
    are computed per draw against that draw's own mean — the observed residual
    is itself a posterior quantity here, not a single fitted-value residual.

    Returns `(block, warnings)` in the shape S4 established:

    - `block["status"]` is `"ok"` (checked, every statistic inside its band),
      `"moderate"`, `"severe"` (the worst band any statistic reached), or
      `"unavailable"` (the check could not run — unchecked, not clean, rule 3).
      `None` when there was nothing to check.
    - `block["statistics"]` carries **every** statistic with its p-value, not
      only the flagged ones, so an `ok` is evidence rather than an assertion
      and S10 has the series-level material it needs.
    - `warnings` is self-contained prose, one string per flagged statistic.
    """
    if y_rep is None or mu is None:
        return None, []

    y = np.asarray(y, dtype=float)
    n = len(y)
    # Rule 3: a non-finite replicate or mean draw makes every statistic below
    # NaN, and a NaN p-value rounds to `null` on the agent payload — a check
    # that reads as absent rather than as failed. Withhold the whole block
    # under a named status with its reason instead.
    reason = ""
    if y_rep.ndim != 2 or mu.ndim != 2 or y_rep.shape != mu.shape or y_rep.shape[1] != n:
        reason = (
            f"replicated series of shape {getattr(y_rep, 'shape', None)} and mean function of "
            f"shape {getattr(mu, 'shape', None)} do not match the {n} fitted periods"
        )
    elif not np.isfinite(y).all():
        reason = "the fitted series contains non-finite values"
    elif not np.isfinite(y_rep).all() or not np.isfinite(mu).all():
        reason = "the posterior predictive draws contain non-finite values"
    if reason:
        msg = (
            f"The fit for '{target}' could not be checked against its own posterior "
            f"predictive distribution: {reason}. That is an unchecked model, not a "
            "validated one — if this node's likelihood is wrong for its data, nothing "
            "here will say so (see docs/model.md)."
        )
        logger.warning(msg)
        return (
            {"status": "unavailable", "statistics": [], "n_draws": 0, "reason": reason},
            [msg],
        )

    obs = _ppc_test_statistics(y, mu.mean(axis=0))
    per_draw_obs = {k: [] for k in obs}
    per_draw_rep = {k: [] for k in obs}
    for rep_i, mu_i in zip(y_rep, mu):
        o = _ppc_test_statistics(y, mu_i)
        r = _ppc_test_statistics(rep_i, mu_i)
        for k in obs:
            per_draw_obs[k].append(o[k])
            per_draw_rep[k].append(r[k])

    n_draws = int(y_rep.shape[0])
    statistics: List[Dict[str, Any]] = []
    warnings: List[str] = []
    worst = "ok"
    for name in ("min", "max", "resid_max", "resid_acf1"):
        o = np.asarray(per_draw_obs[name], dtype=float)
        r = np.asarray(per_draw_rep[name], dtype=float)
        # Mid-p. `>=` alone makes a statistic with ties (a count series whose
        # minimum is 0 in most replicates) return p = 1.000 on a *correctly*
        # specified node — measured, and it put the only false alarm of the
        # probe on the good world. Splitting the tied mass removes it.
        p_one = float(np.mean(r > o) + 0.5 * np.mean(r == o))
        p_two = float(2.0 * min(p_one, 1.0 - p_one))
        band = "ok"
        if p_two < _PPC_P_SEVERE:
            band = "severe"
        elif p_two < _PPC_P_MODERATE:
            band = "moderate"
        statistics.append(
            {
                "statistic": name,
                "p_value": p_two,
                "observed": float(o.mean()),
                "replicated_mean": float(r.mean()),
                "status": band,
            }
        )
        if band == "ok":
            continue
        if worst != "severe":
            worst = "severe" if band == "severe" else "moderate"
        msg = _ppc_warning(target, grain, n, name, p_two, float(o.mean()), float(r.mean()), band)
        warnings.append(msg)
        logger.warning(msg)

    statistics.sort(key=lambda s: s["p_value"])
    return (
        {"status": worst, "statistics": statistics, "n_draws": n_draws, "reason": None},
        warnings,
    )


#: Roadmap S10. The quantiles of the replicated series kept per fitted period,
#: and the whole of what S10 persists.
#:
#: **Why a band and not the replicates.** S3's `_posterior_predictive_draws`
#: builds a `(n_draws, n_periods)` replicate array inside the model context and
#: discards it, for the reason its docstring gives: on White Cube's
#: `trials_started` at the full window that array is 500 x 790 float64 =
#: **3.16 MB**, and the matching `mu` another 3.16 MB, on every fit, in a cache
#: whose budget is measured in gigabytes (rule 2 — bound the thing that grows
#: with the loaded window). Storing them so the UI could draw them would put
#: 6.3 MB on every trace to render a chart 400 pixels wide. Measured on that
#: same fit, five quantiles of the same array are **31.6 kB** as numpy,
#: **160 kB** as the Python lists that ride on the `FitResult` (which is what
#: `_trace_nbytes` meters), and **88 kB** as the JSON the browser gets — 0.6%
#: of the 24.6 MB trace they ride with. They scale on the same axis the trace
#: does, so the existing byte budget bounds them in proportion, and
#: `_trace_nbytes` counts them explicitly rather than relying on that ratio
#: continuing to hold.
#:
#: Recomputing on demand behind a route was the other candidate and is worse
#: than either: `sample_posterior_predictive` needs the model *graph*, not the
#: trace, so a route would have to refit the node — a minute of NUTS to redraw
#: a chart, and a second posterior that is not the one the reported p-values
#: were computed from.
#:
#: Five and not three: the outer pair is the 95% interval the verdict is about,
#: the inner pair keeps a wide band from reading as "anything would fit", and
#: the median is what the eye tracks against the observed line. Estimated from
#: 500 thinned draws, so the outer pair rests on ~12 order statistics each —
#: enough for a band, which is why S3's p-values do not need more draws either.
_PPC_BAND_QUANTILES = {
    "lo95": 0.025,
    "lo50": 0.25,
    "median": 0.5,
    "hi50": 0.75,
    "hi95": 0.975,
}


def _ppc_band(
    y: np.ndarray,
    y_rep: Optional[np.ndarray],
    dates: pd.DatetimeIndex,
    y_mean: float,
    y_std: float,
    is_residual: bool,
    target: str,
    observed: Optional[np.ndarray] = None,
) -> Optional[Dict[str, Any]]:
    """Roadmap S10: the per-period material for an observed-vs-replicated plot.

    S3 asks whether the model could have generated its own data and answers in
    four p-values. This is the same question with the answer left in its
    original shape — the series, and the spread of series the fitted model
    generates around it — because a reader who is told `min` failed at p = 0.016
    still cannot see *where*, and a reader who is shown the band can.

    Returns a block whose arrays are all length `n_periods` and all JSON-safe,
    or `None` when there was nothing to build it from. Rule 3 twice over:

    - Every value is checked finite before it is emitted. One NaN quantile is
      an unhandled 500 through Starlette's `allow_nan=False` encoder, and the
      whole band is withheld under a named `reason` rather than emitted with a
      hole in it — a chart with a gap in the band reads as "the model is
      certain here", which is the opposite of not knowing.
    - `fitted_quantity` says **what** the series is. A formula node fits the
      residual `observed - formula(parents)`, not the metric, so plotting its
      band against the metric's own history would be a chart of two different
      quantities sharing an axis. The caller renders the label; the payload
      makes it impossible to render without one.

    Values are returned in the raw units of the fitted quantity (the fit runs
    z-scored; `y_mean`/`y_std` invert that), and the observed series is carried
    here rather than joined client-side against `/metrics/{name}`'s
    `time_series`. That series covers the loaded window, while this one covers
    the *fitted* window — shorter by the lag trim and by `fit_end`, which for
    an RCA fit deliberately stops before the analysis window. Two arrays of
    different length, silently zipped, is a chart that is wrong everywhere
    after the first missing period.

    **Unobserved periods** (roadmap S21; `observed` is the fit's mask, `y_rep`
    then covers the observed periods only). The arrays still span every
    fitted period, so `dates` stays the calendar, and both `observed` and the
    quantiles are `null` at an unobserved one, listed by index in
    `unobserved`. That gap is not the one the rule above forbids: it is
    deliberate, named, and true — no value was observed there and the check
    compared nothing there. `n_observed` is what the caption counts.
    """
    if y_rep is None:
        return None

    y = np.asarray(y, dtype=float)
    n_spine = len(y)
    seen = np.ones(n_spine, dtype=bool) if observed is None else np.asarray(observed, dtype=bool)
    n = int(seen.sum())
    reason = ""
    if len(seen) != n_spine:
        reason = f"an observation mask of {len(seen)} periods does not match {n_spine} fitted"
    elif y_rep.ndim != 2 or y_rep.shape[1] != n:
        reason = (
            f"replicated series of shape {getattr(y_rep, 'shape', None)} do not match the "
            f"{n} fitted periods"
        )
    elif len(dates) != n_spine:
        reason = f"{len(dates)} fitted dates do not match the {n_spine} fitted periods"
    if reason:
        msg = (
            f"The posterior predictive band for '{target}' was not stored: {reason}. The "
            "metric card will say the band is unavailable rather than draw one."
        )
        logger.warning(msg)
        return {"reason": reason}

    # Raw units, so the chart shares an axis with the metric's own history.
    observed = y[seen] * y_std + y_mean
    qs = np.quantile(y_rep, list(_PPC_BAND_QUANTILES.values()), axis=0) * y_std + y_mean

    if not np.isfinite(observed).all() or not np.isfinite(qs).all():
        reason = "the observed series or its replicated quantiles contain non-finite values"
        msg = (
            f"The posterior predictive band for '{target}' was not stored: {reason}. The "
            "metric card will say the band is unavailable rather than draw one."
        )
        logger.warning(msg)
        return {"reason": reason}

    lo, hi = qs[0], qs[-1]
    # The periods the model's own 95% predictive interval misses. Published as
    # indices and deliberately without a threshold, band or verdict of its own:
    # S3's p-values are the verdict on this fit, and a second thresholded
    # number computed from the same draws would be the same diagnostic
    # answering twice (the rule S22 was written for). It is here so the chart
    # can mark the periods and caption how many there are, which is a
    # description of the picture rather than a claim about the model.
    spine_idx = np.flatnonzero(seen)
    outside = [int(spine_idx[i]) for i in np.flatnonzero((observed < lo) | (observed > hi))]

    def on_spine(values: np.ndarray) -> List[Optional[float]]:
        full: List[Optional[float]] = [None] * n_spine
        for i, v in zip(spine_idx, values.tolist()):
            full[i] = v
        return full

    replicated = {name: on_spine(qs[i]) for i, name in enumerate(_PPC_BAND_QUANTILES)}

    return {
        "dates": [d.strftime("%Y-%m-%d") for d in pd.DatetimeIndex(dates)],
        "observed": on_spine(observed),
        "quantiles": dict(_PPC_BAND_QUANTILES),
        "replicated": replicated,
        "outside": outside,
        "n_draws": int(y_rep.shape[0]),
        "n_periods": n_spine,
        # Roadmap S21: how many of those periods had a value the check could
        # compare, and which did not (indices into `dates`).
        "n_observed": n,
        "unobserved": [int(i) for i in np.flatnonzero(~seen)],
        # "metric" | "formula_residual" — see the docstring. Not a boolean:
        # a third fitted quantity later gets a name here rather than a second
        # flag beside this one.
        "fitted_quantity": "formula_residual" if is_residual else "metric",
        "reason": None,
    }


def _ppc_warning(
    target: str,
    grain: str,
    n: int,
    name: str,
    p: float,
    observed: float,
    replicated: float,
    band: str,
) -> str:
    """The prose for one flagged statistic. Each names what the model failed to
    reproduce and what that specifically threatens, because "the PPC failed" is
    not actionable and the reader of a `share_of_gap` is who this has to reach."""
    direction = "above" if observed > replicated else "below"
    head = (
        f"The fitted model for '{target}' does not reproduce its own data on "
        f"'{name}' over the {n} fitted {grain} periods: observed {observed:+.3f} "
        f"against {replicated:+.3f} replicated ({direction}), posterior predictive "
        f"p = {p:.3f}. "
    )
    tail = {
        "min": (
            "The model generates low values the series never reaches — the usual cause is "
            "a Gaussian likelihood on a quantity that cannot go below a floor (a count, a "
            "rate, anything non-negative), which puts posterior mass on impossible values "
            "and mis-states the intervals everywhere, not only at the floor"
        ),
        "max": (
            "The model does not generate peaks the series actually reaches, so the spikes "
            "are being absorbed as noise rather than modeled — anything this node's "
            "intervals say about a period containing one is understated"
        ),
        "resid_max": (
            "One or more periods sit far outside what this model calls noise. A "
            "heavy-tailed or contaminated series fitted Gaussian inflates `sigma_obs` to "
            "cover the outliers, which widens every interval on the node and drags the "
            "trend toward the outlying periods"
        ),
        "resid_acf1": (
            "The residuals are still autocorrelated, so structure the mean function should "
            "carry — momentum, an unmodeled cycle, a lag this tree does not declare — is "
            "being left in the noise term. That understates the uncertainty on every "
            "coefficient, because the fit is treating correlated periods as independent "
            "evidence"
        ),
    }[name]
    close = (
        ". The node's coefficients and its share of any gap are computed from this model, "
        "so read them as conditional on a likelihood the data argues against"
        if band == "severe"
        else ". The fit is usable and this is a caveat on it, not a verdict against it"
    )
    return head + tail + close + " (see docs/model.md)."


def _ppc_unavailable(target: str, reason: str) -> Tuple[Dict[str, Any], List[str]]:
    """Rule 3 for the sampling half of S3: the draws could not be produced, so
    say the model is *unchecked* rather than let the absence of a warning read
    as a model that passed."""
    msg = (
        f"The fit for '{target}' could not be checked against its own posterior "
        f"predictive distribution: {reason}. That is an unchecked model, not a validated "
        "one — if this node's likelihood is wrong for its data, nothing here will say so "
        "(see docs/model.md)."
    )
    logger.warning(msg)
    return (
        {"status": "unavailable", "statistics": [], "n_draws": 0, "reason": reason},
        [msg],
    )


def _seasonal_draws(posterior: Any, seasonality: List[Any], t: np.ndarray) -> np.ndarray:
    """`(n_draws, n_periods)` Fourier seasonal component from a trace.

    Mirrors `_seasonal_component`'s `identifiable_harmonics` filter exactly, for
    the same reason `seasonal_window_delta` does: a harmonic the model skipped
    has no posterior variable to read.
    """
    n_draws = posterior.sizes["chain"] * posterior.sizes["draw"]
    out = np.zeros((n_draws, len(t)))
    for s in seasonality:
        for k in identifiable_harmonics(s.period):
            a = posterior[f"sin_{s.name}_h{k}"].values.reshape(-1)
            b = posterior[f"cos_{s.name}_h{k}"].values.reshape(-1)
            out += np.outer(a, np.sin(2 * np.pi * k * t / s.period))
            out += np.outer(b, np.cos(2 * np.pi * k * t / s.period))
    return out


def _mean_function_draws(
    posterior: Any,
    X: Optional[np.ndarray],
    defn: MetricDefinition,
    t: np.ndarray,
    X_iv: Optional[np.ndarray] = None,
) -> np.ndarray:
    """`(n_draws, n_periods)` mean function *without* the level, from a trace.

    `alpha + seasonal + X @ beta + X_iv @ beta_intervention`, reconstructed in
    numpy from the variables the posterior already holds. Two readers: the
    posterior predictive check (which adds `trend` back) and roadmap S25's
    level recovery (which subtracts this from `y` to get the series the level
    was marginalized against). One function, so the two cannot disagree about
    what the mean function is.
    """
    n_draws = int(posterior.sizes["chain"] * posterior.sizes["draw"])
    mu = np.zeros((n_draws, len(t)), dtype=float)
    mu += posterior["alpha"].values.reshape(-1, 1)
    mu += _seasonal_draws(posterior, defn.seasonality, t)
    if X is not None:
        # `beta` is the Deterministic stack in `list(dag.predecessors)`
        # order — the same axis order every other component reads.
        mu += posterior["beta"].values.reshape(-1, X.shape[1]) @ X.T
    if X_iv is not None:
        # Roadmap S24: the declared steps are part of the mean function,
        # so the check asks whether the model reproduces the series
        # *given* them — `ppc.conditioned_on_interventions` says so.
        mu += posterior["beta_intervention"].values.reshape(-1, X_iv.shape[1]) @ X_iv.T
    return mu


def _posterior_predictive_draws(
    pm: Any,
    trace: Any,
    X: Optional[np.ndarray],
    defn: MetricDefinition,
    t: np.ndarray,
    random_seed: Optional[int] = None,
    X_iv: Optional[np.ndarray] = None,
    marginalized: bool = False,
    likelihood: str = "gaussian",
    y_mean: float = 0.0,
    y_std: float = 1.0,
    observed: Optional[np.ndarray] = None,
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], Optional[str]]:
    """Replicated series and the matching mean function, for S3.

    Two ways to draw the replicates, one distribution. On the explicit-latent
    path (the ADVI variants) the graph has an observed node, so
    `sample_posterior_predictive` draws from it, and this must be called
    **inside** the model context. On the marginalized path (NUTS, roadmap
    S25) the level was integrated out and there is no observed node to draw
    from, so the replicate is drawn directly as `mu + N(0, sigma_obs^2)` from
    the joint draws — `mu` including the recovered `trend` — which is exactly
    what the observed node's distribution is. The four statistics and their
    bands do not move. A non-Gaussian node (roadmap S20) draws through
    `observation_draws` on every sampler.

    Two things are load-bearing here. The posterior is thinned to
    `_PPC_DRAWS` *before* the replicates are drawn — a 4-chain, 1000-draw
    trace over an 830-period window is 3.3M floats of replicates and as many
    again of mean function, allocated on every fit, and the p-value cannot use
    that precision (rule 2's reasoning applied to a transient: bound the thing
    that grows with the window).

    And `mu` is reconstructed in numpy from `alpha`/`trend`/`beta` plus the
    seasonal coefficients rather than added to the graph as a
    `pm.Deterministic`. A stored `mu` would be a second trend-sized array on
    every trace *forever*, in a cache the trace cap is measured in gigabytes
    against, to hold values that are an exact function of variables already
    there.

    `observed` (roadmap S21): when some periods were unobserved, both arrays
    come back over the **observed periods only**, `(n_draws, n_observed)`. The
    explicit latent's observed node already covers only those; the numpy
    paths subset the mean before drawing. A replicate at an unobserved period
    would be compared with nothing, and at a period whose parent is undefined
    its mean function holds a placeholder rather than a regressor value.

    Returns `(y_rep, mu, None)`, or `(None, None, reason)` if either could not
    be produced — never a partial or invented result.
    """
    try:
        posterior = trace.posterior
        n_draws = int(posterior.sizes["chain"] * posterior.sizes["draw"])
        if n_draws < 1:
            return None, None, "the posterior carries no draws"
        step = max(1, n_draws // _PPC_DRAWS)
        thinned = trace.sel(draw=slice(None, None, step)) if step > 1 else trace
        post = thinned.posterior

        mu = _mean_function_draws(post, X, defn, t, X_iv)
        mu += post["trend"].values.reshape(-1, len(t))
        if observed is not None:
            mu = mu[:, np.asarray(observed, dtype=bool)]

        if marginalized:
            rng = np.random.default_rng(_seed_stream(random_seed, _PPC_STREAM))
            sigma_obs = post["sigma_obs"].values.reshape(-1, 1)
            y_rep = mu + sigma_obs * rng.standard_normal(mu.shape)
        elif likelihood != "gaussian":
            # Roadmap S20: drawn from the declared likelihood in numpy rather
            # than through the graph, on every sampler, so the replicates come
            # back in the normalized units the statistics below are computed
            # in (the count's observed node is on the raw scale).
            rng = np.random.default_rng(_seed_stream(random_seed, _PPC_STREAM))
            noise = post[LIKELIHOOD_NOISE_PARAM[likelihood]].values.reshape(-1, 1)
            y_rep = observation_draws(likelihood, mu, noise, y_mean, y_std, rng)
        else:
            pp = pm.sample_posterior_predictive(
                thinned,
                var_names=["obs"],
                random_seed=random_seed,
                progressbar=False,
            )
            y_rep = pp.posterior_predictive["obs"].values.reshape(-1, mu.shape[1])

        if mu.shape != y_rep.shape:
            return (
                None,
                None,
                (
                    f"reconstructed mean function of shape {mu.shape} does not match the "
                    f"replicated series of shape {y_rep.shape}"
                ),
            )
        return y_rep, mu, None
    except Exception as exc:  # pragma: no cover - defensive; rule 3
        return None, None, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Roadmap S25: the local level, integrated out of the NUTS fit.
#
# With every other term fixed, the model is a linear Gaussian state-space model
#
#     y[t]     = mu[t] + level[t] + eps[t],   eps ~ N(0, sigma_obs^2)
#     level[t] = level[t-1] + eta[t],         eta ~ N(0, sigma_trend^2), level[-1] = 0
#
# and `cumsum(sigma_trend * z)` with `z ~ N(0, 1)` *is* that random walk. So
# `p(y | theta)` with the level integrated out is computed exactly by the
# Kalman filter's prediction-error decomposition (Harvey 1989; Durbin & Koopman
# 2012, ch. 7), NUTS samples only theta, and the level is recovered afterwards
# by exact conditional draws (forward-filtering backward-sampling:
# Fruhwirth-Schnatter 1994; Carter & Kohn 1994). The posterior is the same
# posterior; what changes is that the sampler no longer integrates one tightly
# coupled latent per period with tiny steps (design:
# knowledge/speed_and_warm_analyses_design.md §1–§2).
# ---------------------------------------------------------------------------

#: Independent random streams derived from a fit's `random_seed`, so the level
#: recovery and the replicate draws are reproducible from the one seed the
#: caller passed and never share draws with each other. The integers only name
#: the stream (`SeedSequence` entropy); changing one changes the numbers a
#: seeded fit reports, within Monte-Carlo error.
_LEVEL_STREAM = 25
_PPC_STREAM = 3


def _seed_stream(random_seed: Optional[int], stream: int) -> np.random.SeedSequence:
    """A `SeedSequence` for one named stream of a fit's seed (fresh entropy if None)."""
    if random_seed is None:
        return np.random.SeedSequence()
    return np.random.SeedSequence([int(random_seed), stream])


def _level_is_marginalized(inference_method: str, likelihood: str = "gaussian") -> bool:
    """Whether this fit integrates the local level out of the sampled model.

    The dispatch is by **likelihood**, not by node: the Kalman filter is exact
    only for a Gaussian observation model with a variance that does not depend
    on the level. Roadmap S20's alternatives (`parser.LIKELIHOODS`) end that —
    a count has no Gaussian innovation, and a variance that scales with the
    mean depends on the state being integrated out — so a node that declares
    one keeps the explicit latent. This is the one place that decision lives.

    That holds for the trend's kind as well (roadmap S8): a local linear
    trend under a declared likelihood samples its level *and* its slope as
    explicit latents, the same model the two-state filter integrates for a
    Gaussian node. It is never downgraded to a level.

    NUTS only. The ADVI variants keep the explicit per-period latent because
    their PSIS k-hat (S2) was measured against that parameterization, and the
    benchmark that retired them as a default is a statement about it.
    """
    return inference_method == "nuts" and likelihood == "gaussian"


def _kalman_local_level_loglik(
    r: Any, sigma_trend: Any, sigma_obs: Any, observed: Optional[np.ndarray] = None
) -> Any:
    """`log p(r | sigma_trend, sigma_obs)` with the local level integrated out.

    `r = y - mu` is the series the level has to explain. A scalar Kalman
    filter: predict `P += sigma_trend^2`; innovation `v = r[t] - a` with
    variance `F = P + sigma_obs^2`; gain `K = P / F`; update `a += K v`,
    `P *= 1 - K`; accumulate `-0.5 (log 2 pi F + v^2 / F)`. Started at
    `a0 = 0, P0 = 0`, so the first prediction is `N(0, sigma_trend^2)` —
    exactly the explicit model's `level[0] = sigma_trend * z[0]`.

    `observed` (roadmap S21) is a boolean per period, or None when every
    period was observed. At an unobserved period the filter **predicts and
    does not update**: the gain is zero, so the level carries forward with its
    variance grown by `sigma_trend^2`, and the period adds nothing to the
    likelihood. That is the exact marginal likelihood of the observed periods
    alone (Durbin & Koopman 2012, §4.10) — the model the explicit latent
    defines with its likelihood restricted to `y[observed]`. `r` must still be
    finite everywhere (a NaN times a zero gain is NaN); `fit_metric` places a
    zero at each unobserved period that no term reads.

    Must be compiled with the numba backend (`fit_metric` passes
    `compile_kwargs={"mode": "NUMBA"}`): under the C backend the scan's
    per-step overhead dominates a scalar recursion and the fit is ~3x *slower*
    than the explicit latent it replaces (design §2.2).
    """
    import pytensor
    import pytensor.tensor as pt

    s2 = sigma_trend**2
    o2 = sigma_obs**2

    if observed is None:
        # The fully observed filter exactly as it was before S21, so a fit
        # with no unobserved period compiles the identical graph.
        def step(r_t, a, P, s2, o2):
            P = P + s2
            F = P + o2
            v = r_t - a
            K = P / F
            return a + K * v, P * (1 - K), -0.5 * (pt.log(2 * np.pi * F) + v**2 / F)

        sequences = [r]
    else:

        def step(r_t, m_t, a, P, s2, o2):
            P = P + s2
            F = P + o2
            v = r_t - a
            K = m_t * P / F
            return a + K * v, P * (1 - K), m_t * -0.5 * (pt.log(2 * np.pi * F) + v**2 / F)

        sequences = [r, pt.as_tensor(np.asarray(observed, dtype=np.float64))]

    kwargs = dict(
        sequences=sequences,
        outputs_info=[pt.zeros(()), pt.zeros(()), None],
        non_sequences=[s2, o2],
    )
    # PyTensor 2.36+ deprecates returning the (empty) updates dict; older
    # releases, which the `pymc` floor still admits, do not take the flag.
    if "return_updates" in inspect.signature(pytensor.scan).parameters:
        _, _, ll = pytensor.scan(step, return_updates=False, **kwargs)
    else:  # pragma: no cover - older pytensor
        (_, _, ll), _ = pytensor.scan(step, **kwargs)
    return ll.sum()


def _ffbs_local_level(
    r: np.ndarray,
    s2: np.ndarray,
    o2: np.ndarray,
    rng: np.random.Generator,
    observed: Optional[np.ndarray] = None,
) -> np.ndarray:
    """One exact draw of `level | r, theta` per posterior draw, vectorized.

    `r` is `(n_draws, T)`; `s2`/`o2` are `(n_draws,)` variances. The forward
    pass is the same filter as `_kalman_local_level_loglik` (the same `a0 = 0,
    P0 = 0` start); the backward pass samples `level[T-1]` from its filtered
    distribution and each earlier state from its conditional given the one
    after it (Carter & Kohn 1994; Fruhwirth-Schnatter 1994). These are draws
    from the joint posterior, not smoothed means: the recovered `trend` carries
    the level's full posterior uncertainty, as the explicit latent's did.

    The posterior variances are written in their subtraction-free forms
    (`P (1 - K) = P_pred o2 / F`, `P - J P = P s2 / (P + s2)`), so a
    near-deterministic level cannot produce a negative variance.

    `observed` (roadmap S21): at an unobserved period the filtered moments are
    the predicted ones — no update — and the backward pass is unchanged, so
    the level there is drawn from its conditional given the observed periods
    either side of it, wider the further it sits from one.
    """
    n, T = r.shape
    a_f = np.empty((n, T))
    P_f = np.empty((n, T))
    a = np.zeros(n)
    P = np.zeros(n)
    for t in range(T):
        P_pred = P + s2
        if observed is not None and not observed[t]:
            P = P_pred
        else:
            F = P_pred + o2
            K = P_pred / F
            a = a + K * (r[:, t] - a)
            P = P_pred * o2 / F
        a_f[:, t] = a
        P_f[:, t] = P

    z = rng.standard_normal((n, T))
    level = np.empty((n, T))
    level[:, T - 1] = a_f[:, T - 1] + np.sqrt(P_f[:, T - 1]) * z[:, T - 1]
    for t in range(T - 2, -1, -1):
        denom = P_f[:, t] + s2
        J = P_f[:, t] / denom
        mean = a_f[:, t] + J * (level[:, t + 1] - a_f[:, t])
        var = P_f[:, t] * s2 / denom
        level[:, t] = mean + np.sqrt(var) * z[:, t]
    return level


# ---------------------------------------------------------------------------
# Roadmap S8: a trend with a slope. The local linear trend
#
#     level[t] = level[t-1] + slope[t-1] + eta[t],   eta  ~ N(0, sigma_trend^2)
#     slope[t] = slope[t-1] + zeta[t],               zeta ~ N(0, sigma_slope^2)
#     level[-1] = 0,  slope[-1] ~ N(0, _SLOPE0_SD^2)
#
# is still linear and Gaussian, so the S25 machinery carries over with a
# two-dimensional state: the same prediction-error decomposition, and an exact
# draw of the states afterwards (by a simulation smoother rather than backward
# sampling — see `_sample_local_linear`). `sigma_slope = 0` is the fixed-drift limit — the slope is
# then one unknown constant, and the trend is a random walk with drift.
#
# The level's forecast under this trend is not flat: `k` periods past the last
# fitted one it is `level[-1] + k * slope[-1]`. Every reader that projects the
# trend beyond the fit goes through `trend_at`, so that is stated once.
# ---------------------------------------------------------------------------

TREND_LEVEL = "level"
TREND_LOCAL_LINEAR = "local_linear"

#: Prior sd of the slope before the first fitted period, in z-scored units per
#: period. Wide on purpose: a series that climbs across its whole range over
#: `T` periods has a slope near `3.5 / T`, so 0.1 covers any window of 35+
#: periods without informing it, and the data identifies a constant drift
#: sharply. The shrinkage S8 asks for is on the slope's *innovation*
#: (`trend.slope_sigma`), not on the slope.
_SLOPE0_SD = 0.1

#: NUTS `target_accept` for the one fit that samples the slope as an explicit
#: latent: a local linear trend under a declared non-Gaussian likelihood
#: (roadmap S20), which the Kalman filter cannot integrate out. Every other
#: fit keeps 0.9. Measured on the planted worlds of
#: `tests/test_local_linear_trend.py` (120 periods, same seed): 18 and 21
#: divergences at 0.9 for the count and the mean-scaled Gaussian, 1 and 1 at
#: 0.97, for about a fifth more wall time. The slope walk is a second
#: per-period latent whose effect on the level accumulates, which is the
#: geometry smaller steps help with.
_EXPLICIT_SLOPE_TARGET_ACCEPT = 0.97

#: `trend.slope_sigma`'s default, for a node whose slope comes from the policy
#: in `trend_kind` rather than from a `trend:` block. Kept equal to
#: `TrendConfig.slope_sigma`'s default.
_DEFAULT_SLOPE_SIGMA = 0.001


def trend_kind(dag: nx.DiGraph, target: str) -> str:
    """Which trend `target`'s fit carries: `"level"` or `"local_linear"`.

    The one place that decision lives (roadmap S8). A kind the author declared
    in the YAML (`trend.kind`) always wins. Where none is declared the answer
    is the engine's default, which is the local level for every node today.

    This takes the DAG, not just the definition, because the open question is
    a default by *role*: the measured forecast bias sits on nodes with no
    parents that are flows or stocks (a source has nothing to carry growth),
    and not on rates or on nodes with a learned parent
    (knowledge/innovation_rca_design.md §6.1). That policy is one line here —
    `dag.in_degree(target) == 0 and defn.kind in ("flow", "stock")` — and is
    deliberately not applied: the slope competes with a growing parent for the
    same movement, and the default is a decision that has not been made.
    """
    defn: MetricDefinition = dag.nodes[target]["definition"]
    if defn.trend is not None and defn.trend.kind is not None:
        return defn.trend.kind
    return TREND_LEVEL


def _kalman_local_linear_loglik(
    r: Any,
    sigma_trend: Any,
    sigma_slope: Any,
    sigma_obs: Any,
    slope0_sd: float = _SLOPE0_SD,
    observed: Optional[np.ndarray] = None,
) -> Any:
    """`log p(r | sigma_trend, sigma_slope, sigma_obs)`, level and slope integrated out.

    The two-state counterpart of `_kalman_local_level_loglik`, with the 2x2
    algebra written out in scalars so the scan stays a scalar recursion (the
    reason the numba backend makes it fast). State mean `(a1, a2)` = (level,
    slope), covariance `(P11, P12, P22)`:

        predict   a1 += a2
                  P11 += 2 P12 + P22 + sigma_trend^2;  P12 += P22;  P22 += sigma_slope^2
        observe   v = r[t] - a1,  F = P11 + sigma_obs^2,  K = (P11, P12) / F
        update    a += K v;  P11 *= o2 / F;  P12 *= o2 / F;  P22 -= P12_pred^2 / F

    Started at `a = 0`, `P = diag(0, slope0_sd^2)`: the level starts at zero as
    the local level does, and the slope before the first period carries its
    prior. `sigma_slope` may be an exact zero (the fixed-drift limit).

    `observed` (roadmap S21) works as in `_kalman_local_level_loglik`: at an
    unobserved period both states are predicted and not updated — the level
    moves on by the slope and both variances grow — and the period adds
    nothing to the likelihood.
    """
    import pytensor
    import pytensor.tensor as pt

    s2 = sigma_trend**2
    q2 = sigma_slope**2
    o2 = sigma_obs**2

    if observed is None:
        # The fully observed filter exactly as it was before S21.
        def step(r_t, a1, a2, P11, P12, P22, s2, q2, o2):
            a1 = a1 + a2
            P11 = P11 + 2 * P12 + P22 + s2
            P12 = P12 + P22
            P22 = P22 + q2
            F = P11 + o2
            v = r_t - a1
            K1 = P11 / F
            K2 = P12 / F
            return (
                a1 + K1 * v,
                a2 + K2 * v,
                P11 * o2 / F,
                P12 * o2 / F,
                P22 - K2 * P12,
                -0.5 * (pt.log(2 * np.pi * F) + v**2 / F),
            )

        sequences = [r]
    else:

        def step(r_t, m_t, a1, a2, P11, P12, P22, s2, q2, o2):
            a1 = a1 + a2
            P11 = P11 + 2 * P12 + P22 + s2
            P12 = P12 + P22
            P22 = P22 + q2
            F = P11 + o2
            v = r_t - a1
            K1 = m_t * P11 / F
            K2 = m_t * P12 / F
            # `1 - m + m o2 / F` is `o2 / F` at an observed period and `1` at
            # an unobserved one: the subtraction-free update, or none.
            shrink = 1 - m_t + m_t * o2 / F
            return (
                a1 + K1 * v,
                a2 + K2 * v,
                P11 * shrink,
                P12 * shrink,
                P22 - K2 * P12,
                m_t * -0.5 * (pt.log(2 * np.pi * F) + v**2 / F),
            )

        sequences = [r, pt.as_tensor(np.asarray(observed, dtype=np.float64))]

    zero = pt.zeros(())
    kwargs = dict(
        sequences=sequences,
        outputs_info=[zero, zero, zero, zero, pt.as_tensor(np.float64(slope0_sd) ** 2), None],
        non_sequences=[s2, q2, o2],
    )
    if "return_updates" in inspect.signature(pytensor.scan).parameters:
        *_, ll = pytensor.scan(step, return_updates=False, **kwargs)
    else:  # pragma: no cover - older pytensor
        (*_, ll), _ = pytensor.scan(step, **kwargs)
    return ll.sum()


def _sample_local_linear(
    r: np.ndarray,
    s2: np.ndarray,
    q2: np.ndarray,
    o2: np.ndarray,
    rng: np.random.Generator,
    slope0_sd: float = _SLOPE0_SD,
    observed: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """One exact draw of `(level, last slope) | r, theta` per posterior draw.

    `r` is `(n_draws, T)`; `s2`/`q2`/`o2` are `(n_draws,)` variances. Returns
    the level path `(n_draws, T)` and the slope at the last period
    `(n_draws,)`.

    This is **not** the backward sampler `_ffbs_local_level` uses, on purpose.
    Carter-Kohn backward sampling inverts the one-step prediction covariance
    at every period, and with two states that matrix is singular whenever the
    states are deterministic given each other: exactly under fixed drift
    (`q2 = 0`), and to machine precision at the first periods of any draw
    with a small `sigma_trend`, where one observation cannot tell the level
    from the slope that produced it. Written that way, a draw with
    `sigma_trend` near 1e-9 returned NaN or a level tens of sds from the
    data — measured, and the kind of value rule 3 exists to keep out of a
    payload.

    So the draw is taken by the simulation smoother of Durbin & Koopman
    (2002) instead: simulate a path `x+` and a series `r+` from the model's
    own prior, smooth the *difference* `r - r+`, and add the smoothed mean
    back to `x+`. Because the model is linear and Gaussian that sum is an
    exact draw from `x | r`. The smoother is the adjoint recursion (Durbin &
    Koopman 2012, §4.4): `r[t-1] = Z' v[t] / F[t] + L[t]' r[t]`, smoothed
    state `a[t] + P[t] r[t-1]` from the *predicted* moments, which divides by
    nothing but the scalar innovation variance `F = P11 + sigma_obs^2 > 0`.
    The forward pass is the filter of `_kalman_local_linear_loglik`, carried
    in its predicted form.

    `observed` (roadmap S21): at an unobserved period the innovation is
    absent — `F^-1 = 0`, so the gain is zero and `L = T` — which is Durbin &
    Koopman's (2012, §4.10) treatment of a missing observation in both
    passes. The prior path `x+` is still simulated at every period; only the
    smoothing of the difference skips the periods with nothing to smooth.
    """
    r, s2, q2, o2 = (np.asarray(x, dtype=np.float64) for x in (r, s2, q2, o2))
    n, T = r.shape
    sd_s, sd_q, sd_o = np.sqrt(s2)[:, None], np.sqrt(q2)[:, None], np.sqrt(o2)[:, None]

    # A path from the prior, and the series it would have produced.
    slope0 = float(slope0_sd) * rng.standard_normal((n, 1))
    slope_walk = slope0 + np.cumsum(sd_q * rng.standard_normal((n, T)), axis=1)
    entering = np.concatenate([slope0, slope_walk[:, :-1]], axis=1)
    level_plus = np.cumsum(entering + sd_s * rng.standard_normal((n, T)), axis=1)
    slope_plus_end = slope_walk[:, -1]
    del slope_walk, entering
    resid = r - level_plus - sd_o * rng.standard_normal((n, T))

    # Forward: predicted moments of (level, slope) before each observation.
    # Only what the level's smoothed mean reads is kept per period; the slope
    # is wanted at the last period alone.
    A1 = np.empty((n, T))
    P11s = np.empty((n, T))
    P12s = np.empty((n, T))
    V = np.empty((n, T))
    v0 = float(slope0_sd) ** 2
    a1 = np.zeros(n)
    a2 = np.zeros(n)
    P11 = v0 + s2
    P12 = np.full(n, v0)
    P22 = v0 + q2
    seen = np.ones(T, dtype=bool) if observed is None else np.asarray(observed, dtype=bool)
    for t in range(T):
        F = P11 + o2
        v = resid[:, t] - a1 if seen[t] else np.zeros(n)
        A1[:, t], P11s[:, t], P12s[:, t], V[:, t] = a1, P11, P12, v
        if t == T - 1:
            break
        if seen[t]:
            k2 = P12 / F
            # Filtered, then one step on: T = [[1, 1], [0, 1]], Q = diag(s2, q2).
            f1 = a1 + (P11 / F) * v
            f2 = a2 + k2 * v
            f11 = P11 * o2 / F
            f12 = P12 * o2 / F
            f22 = np.maximum(P22 - k2 * P12, 0.0)
        else:
            # Nothing to filter on: the filtered moments are the predicted ones.
            f1, f2, f11, f12, f22 = a1, a2, P11, P12, P22
        a1, a2 = f1 + f2, f2
        P11 = f11 + 2 * f12 + f22 + s2
        P12 = f12 + f22
        P22 = f22 + q2

    # Backward: the adjoint `rho`, with L = T - K Z and K = T P Z' / F.
    level = np.empty((n, T))
    rho1 = np.zeros(n)
    rho2 = np.zeros(n)
    for t in range(T - 1, -1, -1):
        p11, p12 = P11s[:, t], P12s[:, t]
        if seen[t]:
            F = p11 + o2
            k1 = (p11 + p12) / F
            k2 = p12 / F
            rho1, rho2 = V[:, t] / F + (1 - k1) * rho1 - k2 * rho2, rho1 + rho2
        else:
            # `L = T` at a missing observation, so `rho <- T' rho`.
            rho1, rho2 = rho1, rho1 + rho2
        level[:, t] = A1[:, t] + p11 * rho1 + p12 * rho2
        if t == T - 1:
            # `a2`, `P22` still hold the last period's predicted slope moments.
            slope_end = a2 + p12 * rho1 + P22 * rho2
    level += level_plus
    return level, slope_end + slope_plus_end


def _attach_recovered_level(
    trace: Any,
    y: np.ndarray,
    X: Optional[np.ndarray],
    defn: MetricDefinition,
    t: np.ndarray,
    X_iv: Optional[np.ndarray],
    random_seed: Optional[int],
    kind: str = TREND_LEVEL,
    observed: Optional[np.ndarray] = None,
) -> None:
    """Write `trend` into `trace.posterior` for a marginalized fit.

    The same name, dims (`chain`, `draw`, `trend_dim_0`) and shape the explicit
    latent's `pm.Deterministic("trend", ...)` produced, so every reader —
    RCA's trend delta (`rca.py`), the posterior predictive check, the UI's
    trend band — reads it unchanged. Seeded from the fit's `random_seed` on
    its own stream, so a seeded fit stays a pure function of its inputs.

    Under a local linear trend (roadmap S8) the slope is recovered in the same
    pass, and only its last state is kept, as `trend_slope_end` (`chain`,
    `draw`): that is the one slope a forecast needs (`trend_at`), and a
    per-period slope would be a second trend-sized array on every such trace
    in a cache bounded in bytes.
    """
    import xarray as xr

    posterior = trace.posterior
    n_chain, n_draw = int(posterior.sizes["chain"]), int(posterior.sizes["draw"])
    coords = {"chain": posterior["chain"].values, "draw": posterior["draw"].values}
    mu = _mean_function_draws(posterior, X, defn, t, X_iv)
    s2 = posterior["sigma_trend"].values.reshape(-1) ** 2
    o2 = posterior["sigma_obs"].values.reshape(-1) ** 2
    rng = np.random.default_rng(_seed_stream(random_seed, _LEVEL_STREAM))
    if kind == TREND_LOCAL_LINEAR:
        q2 = (
            posterior["sigma_slope"].values.reshape(-1) ** 2
            if "sigma_slope" in posterior
            else np.zeros_like(s2)
        )
        level, slope_end = _sample_local_linear(y[None, :] - mu, s2, q2, o2, rng, observed=observed)
        posterior["trend_slope_end"] = xr.DataArray(
            slope_end.reshape(n_chain, n_draw), dims=("chain", "draw"), coords=coords
        )
    else:
        level = _ffbs_local_level(y[None, :] - mu, s2, o2, rng, observed=observed)
    posterior["trend"] = xr.DataArray(
        level.reshape(n_chain, n_draw, len(t)),
        dims=("chain", "draw", "trend_dim_0"),
        coords={**coords, "trend_dim_0": np.arange(len(t))},
    )


def trend_at(posterior: Any, t_idx: np.ndarray) -> np.ndarray:
    """`(n_draws, len(t_idx))` trend at fitted-index positions, forecast included.

    Inside the fitted period this is the fitted state. Past its end it is the
    trend's *forecast mean path* given each draw's last state: flat for a local
    level, and `trend[-1] + k * slope[-1]` for a local linear trend `k` periods
    out (roadmap S8). No innovation noise is added — a caller that wants the
    forecast's spread simulates the walk forward from here.

    Every reader that looks past the fit calls this, so "what does the trend
    do after the last fitted period" has one answer.
    """
    t_idx = np.asarray(t_idx)
    n_draws = int(posterior.sizes["chain"] * posterior.sizes["draw"])
    trend = posterior["trend"].values.reshape(n_draws, -1)
    last = trend.shape[1] - 1
    out = trend[:, np.minimum(t_idx, last)]
    if "trend_slope_end" in posterior:
        ahead = np.maximum(t_idx - last, 0)
        out = out + posterior["trend_slope_end"].values.reshape(n_draws, 1) * ahead[None, :]
    return out


def simulate_trend_forward(
    posterior: Any,
    horizon: int,
    rng: np.random.Generator,
    draw_idx: Optional[np.ndarray] = None,
) -> np.ndarray:
    """`(n_draws, horizon)` trend over the `horizon` periods after the fit, simulated.

    `trend_at` gives the forecast's mean path; this adds the innovations, so
    the spread across draws is the trend's predictive uncertainty and widens
    with the horizon. A local level walks on from its last state with
    `sigma_trend` steps. A local linear trend (roadmap S8) also carries its
    last slope forward — each step adds the slope entering it — and the slope
    itself keeps walking with `sigma_slope` steps (not at all under fixed
    drift), which is why its interval grows faster than the level's.

    `draw_idx` selects a subset of the flattened `(chain, draw)` draws.
    """
    n_all = int(posterior.sizes["chain"] * posterior.sizes["draw"])
    idx = np.arange(n_all) if draw_idx is None else np.asarray(draw_idx)

    def flat(name: str) -> np.ndarray:
        return posterior[name].values.reshape(n_all, -1)[idx]

    steps = flat("sigma_trend") * rng.standard_normal((len(idx), horizon))
    if "trend_slope_end" in posterior:
        slope_end = flat("trend_slope_end")
        if "sigma_slope" in posterior:
            walk = np.cumsum(flat("sigma_slope") * rng.standard_normal((len(idx), horizon)), axis=1)
            # The slope entering step k is the one that left step k - 1.
            entering = slope_end + np.concatenate([np.zeros((len(idx), 1)), walk[:, :-1]], axis=1)
        else:
            entering = np.broadcast_to(slope_end, steps.shape)
        steps = steps + entering
    return flat("trend")[:, -1:] + np.cumsum(steps, axis=1)


# ---------------------------------------------------------------------------
# Roadmap S20: observation models other than the constant-variance Gaussian.
#
# The mean is the same additive mean on every path,
#
#     E[y[t]] = y_mean + y_std * (alpha + trend[t] + seasonal[t] + (X @ beta)[t] + ...)
#
# an **identity link**, not a log link. That is the decision that keeps this
# change inside the observation model: `alpha`, `trend`, `beta` and `beta_raw`
# mean exactly what they mean on a Gaussian node (additive, in the units they
# always had), so RCA's trend and seasonal deltas, `beta_raw x delta-parent`
# attribution, what-if propagation and the UI trend band read the trace
# unchanged. A log link would make every one of them multiplicative. What the
# identity link costs is that the mean has to be kept positive by hand
# (`_positive_mean`), which matters only for a series that sits at zero for
# long runs; that case is the zero-inflated half of S20 and is not built here.
# ---------------------------------------------------------------------------

#: Scale of the soft floor that keeps a non-Gaussian mean positive, as a share
#: of the fitted series' mean. `s * softplus(mu / s)` is `mu` to within 0.1% of
#: `s` once `mu > 7 s`, so at 2% of the mean it leaves the mean function alone
#: everywhere except where the level has been driven to zero.
_MEAN_FLOOR_SHARE = 0.02


def _positive_mean(mu_raw: Any, y_mean: float, xp: Any = np) -> Any:
    """`mu_raw` (raw units) softly floored above zero. `xp` is numpy or
    `pytensor.tensor`, so the fitted graph and the numpy replicates share one
    definition and cannot disagree about the mean."""
    s = _MEAN_FLOOR_SHARE * y_mean
    soft = np.logaddexp(0.0, mu_raw / s) if xp is np else xp.softplus(mu_raw / s)
    return s * soft + 1e-6 * s


def _mean_scaled_sigma(sigma_obs: Any, mu_raw: Any, y_mean: float, xp: Any = np) -> Any:
    """Per-period noise sd of `mean_scaled_gaussian`, in normalized units:
    `sigma_obs` at the series' mean level, scaled by `sqrt(mean / y_mean)`.

    The floor is added to both sides of the ratio so the sd is bounded away
    from zero. Without it a level driven to zero under a run of exact zeros
    has unbounded density there, and the fit collapses onto the run.
    """
    s = _MEAN_FLOOR_SHARE * y_mean
    return sigma_obs * xp.sqrt((_positive_mean(mu_raw, y_mean, xp) + s) / (y_mean + s))


def _nb_alpha(overdispersion: Any) -> Any:
    """PyMC's negative-binomial `alpha` from the sampled `nb_overdispersion`.

    `Var[y] = mu + overdispersion^2 * mu^2`: the parameter is the coefficient
    of variation the count has *beyond* a Poisson's, so 0 is a Poisson and the
    HalfNormal(1) prior is weakly informative on a scale a reader can check.
    The 1e-6 keeps `alpha` finite at the Poisson limit.
    """
    return 1.0 / (overdispersion**2 + 1e-6)


#: `mean_scaled_gaussian` is refused on a series with this share of exact zeros
#: or more. Measured, not assumed: over White Cube's 32 clean weeks, in the fit
#: windows where `contraction_mrr` was zero in half or more of its periods (24
#: of them) the 7-day surprise score's sd was 3.1 against the default's 1.8,
#: with one week at 14 sd. A variance that shrinks with the mean makes a zero
#: most likely under a level of zero, so the level is pulled down onto the zero
#: periods and the next non-zero one lands far outside the forecast. Below a
#: half it measured no worse than the default on any node (`expansion_mrr`,
#: `direct_conversions`, `reactivations`), so the line is not drawn lower;
#: between a quarter and a half the default's `likelihood_warnings` still fires.
_MEAN_SCALED_MAX_ZERO_SHARE = 0.5

#: The noise parameter each likelihood samples, by name in the posterior.
LIKELIHOOD_NOISE_PARAM = {
    "gaussian": "sigma_obs",
    "mean_scaled_gaussian": "sigma_obs",
    "negative_binomial": "nb_overdispersion",
}


def observation_draws(
    likelihood: str,
    mu: np.ndarray,
    noise: np.ndarray,
    y_mean: float,
    y_std: float,
    rng: np.random.Generator,
) -> np.ndarray:
    """One observation per element of `mu`, drawn from the node's likelihood.

    `mu` is the `(n_draws, n_periods)` mean in **normalized** units (level
    included) and `noise` the `(n_draws, 1)` draws of
    `LIKELIHOOD_NOISE_PARAM[likelihood]`. Returns normalized units too, so
    the posterior predictive check, its band, and any forecast built outside
    the engine (`knowledge/benchmarks/innovation_score.py`) share one
    definition of what the fitted model says an observation looks like.
    """
    if likelihood == "gaussian":
        return mu + noise * rng.standard_normal(mu.shape)
    mu_raw = y_mean + y_std * mu
    if likelihood == "mean_scaled_gaussian":
        return mu + _mean_scaled_sigma(noise, mu_raw, y_mean) * rng.standard_normal(mu.shape)
    if likelihood == "negative_binomial":
        # Gamma-Poisson mixture: the same distribution as PyMC's (mu, alpha).
        alpha = _nb_alpha(noise)
        lam = rng.gamma(shape=alpha, scale=_positive_mean(mu_raw, y_mean) / alpha)
        return (rng.poisson(lam) - y_mean) / y_std
    raise ValueError(f"Unknown likelihood '{likelihood}'")


def _check_likelihood_support(likelihood: str, raw: np.ndarray, target: str) -> None:
    """Refuse a series the declared likelihood has no density for, by name.

    Rule 1 applied to the observation model: rounding a fractional series to
    fit a count likelihood, or clipping a negative one, would be a silent
    substitute for the data.
    """
    if likelihood == "gaussian":
        return
    if (raw < 0).any():
        raise ValueError(
            f"'{target}' declares `likelihood: {likelihood}`, which is for a "
            f"non-negative quantity, but the fitted series goes down to "
            f"{float(raw.min()):g}. Drop the `likelihood` (the default Gaussian "
            "takes signed values), or declare it on the non-negative series this "
            "one is built from."
        )
    if likelihood == "mean_scaled_gaussian":
        zero_share = float((raw == 0.0).mean())
        if zero_share >= _MEAN_SCALED_MAX_ZERO_SHARE:
            raise ValueError(
                f"'{target}' declares `likelihood: mean_scaled_gaussian`, but "
                f"{zero_share:.0%} of its {raw.size} fitted periods are exactly zero. "
                "A variance that shrinks with the mean pulls the fitted level onto "
                "the zero periods, which measured worse than the default on a series "
                "that is zero half the time. Drop the `likelihood` (the default "
                "discloses the zeros in `likelihood_warnings`), or declare "
                "`negative_binomial` if the metric is a whole-number count."
            )
    if likelihood == "negative_binomial":
        fractional = np.abs(raw - np.rint(raw)) > 1e-6 * np.maximum(1.0, np.abs(raw))
        if fractional.any():
            raise ValueError(
                f"'{target}' declares `likelihood: negative_binomial`, a distribution "
                f"over whole-number counts, but {int(fractional.sum())} of its "
                f"{raw.size} fitted periods are not whole numbers. For a non-negative "
                "quantity in other units (currency, hours) whose noise grows with "
                "its level, declare `likelihood: mean_scaled_gaussian` instead."
            )


def intervention_record(iv: Any, grain: str) -> Dict[str, Any]:
    """The payload form of one declared intervention, dates snapped to `grain`.

    One spelling for the fit axis (`FitResult.interventions`), the RCA node,
    `GET /metrics/{name}` and the MCP tools, so a reader never sees the YAML
    date on one surface and the period it snapped to on another. `until` is
    the snapped last period of a pulse, or null.
    """
    start = floor_period(pd.Timestamp(iv.date), grain)
    until = floor_period(pd.Timestamp(iv.until), grain) if iv.until is not None else None
    if iv.kind == "pulse" and until is None:
        until = start
    return {
        "name": iv.name,
        "date": str(start.date()),
        "kind": iv.kind,
        "until": str(until.date()) if until is not None else None,
        "learn_from": iv.learn_from,
    }


def intervention_indicator(record: Dict[str, Any], dates: pd.DatetimeIndex) -> np.ndarray:
    """The 0/1 column a declared intervention contributes over `dates`
    (period starts at the node's grain): `1[t >= date]` for a step,
    `1[date <= t <= until]` for a pulse. Float, so it multiplies a coefficient
    directly; the same function builds the fit's design column and RCA's
    window means, which is what keeps `window_delta` on the payload equal to
    the thing the fitted coefficient multiplies.
    """
    idx = pd.DatetimeIndex(dates)
    start = pd.Timestamp(record["date"])
    on = idx >= start
    if record["kind"] == "pulse":
        on = on & (idx <= pd.Timestamp(record["until"]))
    return on.astype(float)


def _intervention_columns(
    defn: MetricDefinition,
    dates: pd.DatetimeIndex,
    grain: str,
    target: str,
) -> Tuple[Optional[np.ndarray], List[Any], List[Dict[str, Any]], List[Dict[str, str]]]:
    """Build the known-regressor columns for the node's declared interventions
    over the fitted dates (roadmap S24).

    Returns `(X_iv, fitted_ivs, records, dropped)`: the `(n, k)` 0/1 design
    block or None, the `Intervention` objects it was built from (for their
    priors), their payload records (the `beta_intervention` axis), and the
    `{"intervention", "date", "kind", "reason"}` records of the ones left out.

    An intervention whose column is **constant over the fit window is
    dropped**, under the same mechanism and for the same statistical reason
    as a constant parent (issue #113): a column that is all zeros is a
    multiple of nothing and one that is all ones is a multiple of the
    intercept's, so neither coefficient is identified, and neither carries
    information about how the target moved inside the window. The two cases
    get different sentences because they have different remedies. No
    instance inside the window is the case `step_change_design.md` §1.1
    describes — a flip that falls only in the analysis window cannot be
    learned from a fit that ends before it — and the payload says where its
    effect went. On for every period means the author dated the regime
    change *before* the fit window starts, which is what `fit_start` is for.
    """
    if not defn.interventions:
        return None, [], [], []
    window = f"{dates[0].date()} to {dates[-1].date()}"
    cols, fitted, records, dropped = [], [], [], []
    for iv in defn.interventions:
        record = intervention_record(iv, grain)
        col = intervention_indicator(record, dates)
        label = (
            f"declared intervention '{iv.name}' ({record['date']}"
            + (f" to {record['until']}" if record["kind"] == "pulse" else "")
            + ")"
        )
        if not col.any():
            reason = (
                f"{label} has no instance inside the fit window ({window}) and was not "
                "fitted; if the analysis window contains it, its effect is in "
                "`unexplained` or in the parents that moved with it. To size a "
                "one-off from its own periods, declare `learn_from: window` on it."
            )
        elif col.all():
            reason = (
                f"{label} is on for every period of the fit window ({window}), so its "
                "column is the intercept's and its coefficient is not identified; it "
                "was not fitted. A regime that began before the fit window is what "
                "`fit_start` declares, not an intervention."
            )
        else:
            cols.append(col)
            fitted.append(iv)
            records.append(record)
            continue
        dropped.append(
            {
                "intervention": iv.name,
                "date": record["date"],
                "kind": record["kind"],
                "reason": reason,
            }
        )
    for d in dropped:
        logger.warning(
            "Intervention '%s' of '%s' dropped from the fit: %s",
            d["intervention"],
            target,
            d["reason"],
        )
    if not cols:
        return None, [], [], dropped
    return np.column_stack(cols), fitted, records, dropped


def _intervention_component(fitted_ivs: List[Any], X_iv: Optional[np.ndarray], y_std: float):
    """One coefficient per fitted intervention on its own axis
    (`beta_intervention`, `beta_intervention_raw`), never appended to `beta`.

    The indicator column is 0/1 and is not z-scored, so `x_std := 1` and the
    prior — stated in business units like a parent's — rescales by `1 / y_std`
    alone; `beta_intervention_raw = beta_intervention * y_std` is then the
    step's size in the node's units. Default prior Normal(0, 1) in normalized
    space: a step of about one series SD. Must be called inside a pm.Model
    context.
    """
    import pymc as pm

    if X_iv is None:
        return 0.0
    betas = []
    for iv in fitted_ivs:
        if iv.prior is not None:
            if iv.prior.distribution not in _PRIOR_DISTRIBUTIONS:
                raise ValueError(
                    f"Unsupported prior distribution: '{iv.prior.distribution}'. "
                    f"Must be one of {sorted(_PRIOR_DISTRIBUTIONS)}"
                )
            scaled = scale_prior_params(iv.prior.distribution, iv.prior.params, 1.0 / y_std)
            betas.append(
                getattr(pm, iv.prior.distribution)(f"beta_intervention_{iv.name}", **scaled)
            )
        else:
            betas.append(pm.Normal(f"beta_intervention_{iv.name}", mu=0.0, sigma=1.0))
    beta = pm.Deterministic("beta_intervention", pm.math.stack(betas))
    pm.Deterministic("beta_intervention_raw", beta * y_std)
    return pm.math.dot(X_iv, beta)


def _prepare_series(
    defn: MetricDefinition,
    parents: List[str],
    data: pd.DataFrame,
    target: str,
    observed: Optional[np.ndarray] = None,
) -> Tuple[
    np.ndarray,
    Optional[np.ndarray],
    Optional[np.ndarray],
    float,
    float,
    Optional[np.ndarray],
    pd.DatetimeIndex,
    List[str],
    List[Dict[str, str]],
]:
    """
    Build the normalized observation vector y and regressor matrix X.

    Formula nodes: y is the z-scored residual (observed - formula(parents));
    there are no regressors — the structural relationship IS the formula, and
    the BSTS models only what the formula doesn't explain.

    Probabilistic nodes: each parent becomes a z-scored regressor column,
    shifted back by its lag (`lags` in the YAML); the first max-lag rows are
    trimmed so every series aligns with no NaNs.

    **A parent whose column is constant over the fit window is dropped**
    (issue #113), with a WARNING naming the node, the parent and the window.
    The statistics are plain. A constant column is a multiple of the
    intercept's, so its coefficient is not identified: the likelihood is flat
    along it and the posterior would be the prior restated. And it carries no
    information about how the target moved, because it did not move. So
    leaving it out cannot change the posterior on the remaining parents; the
    only thing lost is a claim the data could not have supported. The
    alternative was to refuse the whole node (`_normalize` raising on the
    column), which cost the node its attribution *and* every downstream
    question about it, for a parent that by construction had nothing to say.
    The drop is recorded, never silent: the parent goes on `dropped` with its
    reason, and every surface that reads the fit says the attribution
    excludes it. When **every** parent is constant the node is still refused,
    with a reason that says so — a regression with no varying regressor has
    nothing to learn, and fitting it as a root would be a different model
    from the one the author declared.

    **Unobserved periods** (roadmap S21; `observed` from `_observation_mask`,
    None meaning all observed) keep their row. Every normalization constant,
    the constant-parent test and the median a dropped parent is "held at" are
    computed over the observed periods only — the ones the likelihood reads —
    and `y` and each column of `X` carry an exact `0.0` at an unobserved
    period: a placeholder no likelihood term reads (the filter's gain is zero
    there, the explicit latent's likelihood is indexed past it), present only
    because a NaN would poison the arithmetic around it. It is never a value
    anything reports.

    Returns (y, X, scale, y_mean, y_std, x_stds, dates, fitted, dropped):
    - `scale[i] = x_std_i / y_std` converts raw-unit coefficients into
      normalized space; X and scale are None when there is nothing to regress on.
    - `y_mean`, `y_std` are the normalization constants of the fitted y series
      (the residual, for formula nodes).
    - `x_stds` are the raw per-parent stds of the (lag-shifted) regressors, or
      None when there is no X.
    - `dates` is the date index actually used in the fit, after lag-trimming.
    - `fitted` is the parent list the columns of X correspond to — the axis
      order of `beta` — and `dropped` the `{"parent", "reason"}` records for
      the parents left out, in `parents` order. Both are `[]` for roots and
      formula nodes.
    """
    all_dates = pd.DatetimeIndex(pd.to_datetime(data["date"]))

    lags = defn.lags
    max_lag = max(lags.values(), default=0)
    if observed is None:
        observed = np.ones(max(len(data) - max_lag, 0), dtype=bool)
    observed = np.asarray(observed, dtype=bool)

    def normalize(values: np.ndarray, name: str, level: Optional[float] = None):
        # Over the observed periods, then placed back on the full spine.
        z, mean, std = _normalize(pd.Series(values[observed], name=name), level=level)
        full = np.zeros(len(values), dtype=float)
        full[observed] = z
        return full, mean, std

    # No length guard here: `fit_metric` enforces `MIN_FIT_PERIODS` once, on
    # the same count this function trims to (see `_enforce_fit_length`). A
    # second check here is what let the two paths drift apart in the first place.

    if defn.formula and parents:
        # With lags, the identity is cohort-aligned: A[t] = f(parents with
        # each parent shifted back by its lag). Shift, trim the leading
        # max-lag rows, and fit the residual of the lagged identity.
        parent_arrays = {
            p: data[p].shift(lags.get(p, 0)).values.astype(float)[max_lag:] for p in parents
        }
        target_vals = data[target].values.astype(float)[max_lag:]
        residual = target_vals - eval_formula(defn.formula, parent_arrays)
        # Judged against the target's level, not the residual's own: an exact
        # identity leaves float residue around zero (`a + b + c` against a
        # stored total), which is 200% "variation" relative to itself and
        # nothing at all relative to the metric. Only a residual of exactly
        # 0.0 was refused before, so whether an identity node could be fitted
        # depended on whether its arithmetic happened to round.
        finite_target = target_vals[np.isfinite(target_vals)]
        level = float(np.abs(finite_target).max()) if finite_target.size else None
        y, y_mean, y_std = normalize(residual, f"{target}_residual", level=level)
        return y, None, None, y_mean, y_std, None, all_dates[max_lag:], [], []

    y_series = data[target].iloc[max_lag:] if max_lag > 0 else data[target]
    y, y_mean, y_std = normalize(y_series.to_numpy(dtype=float), target)
    dates = all_dates[max_lag:] if max_lag > 0 else all_dates

    if not parents:
        return y, None, None, y_mean, y_std, None, dates, [], []

    window = f"{dates[0].date()}..{dates[-1].date()}"
    X_cols, x_stds, fitted, dropped = [], [], [], []
    for p in parents:
        shifted = data[p].shift(lags.get(p, 0))
        if max_lag > 0:
            shifted = shifted.iloc[max_lag:]
        values = shifted.to_numpy(dtype=float)
        if effectively_constant(values[observed]):
            # Judged on the column the model would see — lag-shifted and
            # trimmed to the fit window — not on the loaded series. A parent
            # that moves in the analysis window but not before it lands here
            # too: RCA's fit ends at `analysis_start`, and the coefficient a
            # window it never saw would have needed is not one it can learn.
            #
            # "Constant" is the shared scale-relative test, the same one
            # `_normalize` refuses on, so the two cannot disagree about a
            # column (grill 2026-10-05 H1: `std() == 0` passed a price held
            # at 4.99, whose std is 8.9e-16). The median names the level a
            # reader would recognize whichever period carries the rounding.
            held_at = float(np.median(values[observed]))
            reason = f"zero variance over fit window {window} (held at {held_at:g})"
            dropped.append({"parent": p, "reason": reason})
            continue
        col, _, p_std = normalize(values, p)
        X_cols.append(col)
        x_stds.append(p_std)
        fitted.append(p)

    if not fitted:
        raise ValueError(
            f"Every parent of '{target}' ({parents}) is constant over the fit window "
            f"{window} — a regression with no varying regressor has nothing to "
            "learn. Widen the window so at least one parent moves, or declare the "
            "node without parents if none of them ever does."
        )
    # Logged only once the fit is known to proceed: a warning that says "the
    # fit proceeds on the remaining parents" a line above a refusal saying it
    # does not is exactly the kind of log a reader cannot trust.
    for d in dropped:
        logger.warning(
            "Parent '%s' of '%s' dropped from the fit: %s. A constant regressor is "
            "not identified and carries no information about the target's movement, "
            "so the fit proceeds on %s and the attribution excludes '%s'.",
            d["parent"],
            target,
            d["reason"],
            fitted,
            d["parent"],
        )

    x_stds_arr = np.array(x_stds)
    return (
        y,
        np.column_stack(X_cols),
        x_stds_arr / y_std,
        y_mean,
        y_std,
        x_stds_arr,
        dates,
        fitted,
        dropped,
    )


#: Fourier harmonics attempted per seasonality entry, before the Nyquist filter.
_HARMONICS = (1, 2)


def identifiable_harmonics(period: int) -> tuple:
    """The harmonics of `period` a series sampled at its grain can actually
    resolve: harmonic `k` carries `k / period` cycles per step, so Nyquist
    requires `k / period < 1/2`.

    Below that bound the design matrix is rank-deficient and the extra
    parameters are pure prior — sampled but never informed by data:

    - `period 2`: both sin terms are identically zero on integer `t` and the
      second cosine is constant, i.e. collinear with the intercept. Nothing is
      identifiable, which is why the parser rejects it.
    - `period 3`: the second harmonic is an exact linear image of the first
      (`sin_2 = −sin_1`, `cos_2 = cos_1`).
    - `period 4`: the second sine is identically zero.

    Dropping them is not a loss of expressiveness — those columns carry no
    information about the data — but it removes parameters NUTS would otherwise
    have to explore, and stops the model reporting seasonal structure it
    invented from the prior.
    """
    return tuple(k for k in _HARMONICS if 2 * k < period)


def _seasonal_component(seasonality: List[Any], t: np.ndarray):
    """Fourier seasonality: up to 2 sin/cos harmonic pairs per YAML entry,
    Nyquist-filtered by `identifiable_harmonics`.
    Must be called inside a pm.Model context."""
    import pymc as pm

    terms = []
    for s in seasonality:
        for k in identifiable_harmonics(s.period):
            sin_term = np.sin(2 * np.pi * k * t / s.period)
            cos_term = np.cos(2 * np.pi * k * t / s.period)
            a = pm.Normal(f"sin_{s.name}_h{k}", mu=0, sigma=1.0)
            b = pm.Normal(f"cos_{s.name}_h{k}", mu=0, sigma=1.0)
            terms.append(a * sin_term + b * cos_term)
    return sum(terms) if terms else 0.0


def seasonal_window_delta(
    trace: Any,
    seasonality: List[Any],
    t_ref: np.ndarray,
    t_an: np.ndarray,
) -> np.ndarray:
    """Per-posterior-sample (analysis − reference) window mean of the Fourier
    seasonal component, in normalized units. Returns shape (n_samples,).
    Zero-length seasonality returns zeros.

    The seasonal component is parametric in integer time t (days since the
    first fitted date), so unlike the trend it evaluates anywhere — including
    an analysis window outside the fitted period. Because it is linear in the
    coefficients, the per-sample window-mean difference is the coefficients
    dotted with the window-mean difference of the sin/cos design.
    """
    posterior = trace.posterior
    n_samples = posterior.sizes["chain"] * posterior.sizes["draw"]
    delta = np.zeros(n_samples)
    for s in seasonality:
        # Must mirror `_seasonal_component`'s filter exactly: a harmonic it
        # skipped has no posterior variable to read.
        for k in identifiable_harmonics(s.period):
            a = posterior[f"sin_{s.name}_h{k}"].values.reshape(-1)
            b = posterior[f"cos_{s.name}_h{k}"].values.reshape(-1)
            sin_delta = (
                np.sin(2 * np.pi * k * t_an / s.period).mean()
                - np.sin(2 * np.pi * k * t_ref / s.period).mean()
            )
            cos_delta = (
                np.cos(2 * np.pi * k * t_an / s.period).mean()
                - np.cos(2 * np.pi * k * t_ref / s.period).mean()
            )
            delta = delta + a * sin_delta + b * cos_delta
    return delta


def _regression_component(defn: MetricDefinition, parents: List[str], X, scale):
    """One beta per parent: the parent's own prior if present, else the shared
    `coefficient` prior, else weakly informative Normal(0, 1) in normalized
    space. Priors from YAML are stated in business units and rescaled here.
    Must be called inside a pm.Model context."""
    import pymc as pm

    if X is None:
        return 0.0
    betas = []
    for i, p in enumerate(parents):
        prior = defn.priors.get(p) or defn.priors.get("coefficient")
        if prior:
            if prior.distribution not in _PRIOR_DISTRIBUTIONS:
                raise ValueError(
                    f"Unsupported prior distribution: '{prior.distribution}'. "
                    f"Must be one of {sorted(_PRIOR_DISTRIBUTIONS)}"
                )
            scaled = scale_prior_params(prior.distribution, prior.params, scale[i])
            betas.append(getattr(pm, prior.distribution)(f"beta_{p}", **scaled))
        else:
            betas.append(pm.Normal(f"beta_{p}", mu=0.0, sigma=1.0))
    beta = pm.Deterministic("beta", pm.math.stack(betas))
    pm.Deterministic("beta_raw", beta / scale)
    return pm.math.dot(X, beta)


#: The sampler budget, written once (roadmap C27).
#:
#: These four numbers used to be spelled three times — `fit_metric`'s own
#: defaults, `run_rca`/`run_scenario`'s pass-through defaults, and
#: `POST /analyze/{name}`'s `Query(default=...)` — and the spellings disagreed.
#: `/analyze` warmed up for 500 steps while every analysis route warmed up for
#: 1000, so one node fitted over one window came back from a different
#: adaptation depending on which URL asked. That was harmless while `/analyze`
#: was the only NUTS path and the analyses ran ADVI (which never reads `tune`);
#: roadmap S2's Option C put every route on NUTS and made it two defensible-
#: but-unequal posteriors for one question, with nothing in either payload
#: saying which one the reader got. The engine is supposed to be a pure
#: function of (DAG, data, target).
#:
#: Every call site — orchestrator default, route default, and the numbers the
#: UI prints at the reader — reads these, and
#: `tests/test_project_invariants.py` fails on a literal written anywhere else.
#:
#: The values, and why each:
#:
#: * ``NUTS_TUNE = 1000`` is PyMC's own default and the more conservative of
#:   the two budgets that were in the tree. Measured across 5 seeds on four
#:   probabilistic nodes of `knowledge/b2b_mrr_tree.yml` (draws=500, 4 chains),
#:   500 and 1000 warm-up steps are not distinguishable on adaptation quality:
#:   two nodes improved at 1000, two got worse, and the seed-to-seed spread on
#:   one node at fixed settings (3 to 196 divergences) is far larger than the
#:   gap between the budgets. So the measurement does not pick a winner, and
#:   the tie is broken on cost and honesty: standardizing *up* moves no RCA or
#:   what-if figure (they already warm up 1000), costs ~15-30% wall clock on
#:   `/analyze` alone, and makes the UI's own "after 1,000 discarded tuning
#:   steps" true — it has been telling readers that while the route ran 500.
#: * ``NUTS_DRAWS = 500`` per chain — 2,000 posterior draws over 4 chains, and
#:   what every route already ran. `fit_metric`'s old `draws=1000` default was
#:   reachable only by direct callers, all of which pass the parameter, so it
#:   was a fourth number nobody sampled at. Measured bulk ESS at 500x4 on the
#:   nodes above is 213-921, well clear of the 100 that flags a fit "suspect",
#:   and the doubling is not free: one 830-day NUTS fit is 27.0 MB of posterior,
#:   so 1000 draws would halve `MAX_CACHED_TRACE_BYTES`'s capacity from ~19
#:   cached fits to ~9 (see `breakdown/api/trees.py`).
#: * ``NUTS_CHAINS = 4`` — already agreed everywhere; hoisted so it cannot
#:   start disagreeing.
#: * ``ADVI_ITERATIONS = 20_000`` is the ADVI analogue and had *not* split: no
#:   caller overrides it and no route exposes it. It is hoisted anyway, because
#:   "one spelling today" is exactly what `tune` had before `/analyze` grew its
#:   own, and the UI prints this number too.
NUTS_DRAWS = 500
NUTS_TUNE = 1000
NUTS_CHAINS = 4
ADVI_ITERATIONS = 20_000

#: The seed every path that fits on the caller's behalf passes, for the same
#: reason as the four budgets above and enforced by the same invariant test
#: (roadmap **S22**, half (a)).
#:
#: `run_rca` and `run_scenario` each wrote `random_seed=0` at their own fit call
#: site; `POST /analyze/{name}` passed nothing at all. So the manual-fit route —
#: the one the UI's Analyze button and the "confirm this with NUTS" workflow
#: both use — returned a *different* fit from the same request each time, and
#: with `?inference_method=advi` a different PSIS k-hat with it: measured
#: 2026-08-27 on the White Cube tree at full window, two consecutive calls gave
#: `customer_churn_rate` 1.23 then 1.91 and `trials_started` 0.94 then 1.19.
#: The published verdict held (`unusable` both times), but a diagnostic that
#: answers differently about the same fit is not a diagnostic, and a k-hat near
#: a band edge would have straddled it.
#:
#: Zero, because that is what the two orchestrators already used, so no cached
#: or published RCA figure moves. A fixed seed does not make the fit *correct*
#: — it makes it reproducible, which is the property `fit_metric`'s docstring
#: has always claimed and one route quietly did not have.
FIT_RANDOM_SEED = 0


def _accumulation_residual_frame(defn, target: str, grained, frame: pd.DataFrame, grain: str):
    """An accumulating stock's fit, restated as a fetched formula node's
    (roadmap S26): `S[t] = S[t-1] + Σ inflows[t] − Σ outflows[t]`, with the
    previous level as one more column.

    Both forms with a measurable residual reduce to that identity, since in
    Form R with declared outflows `h · S[t-1]` *is* the outflow. The fit is of
    the residual, so a standing definitional mismatch lands in the level and a
    sudden one (a sync gap, a write-off) in the node's own departure, which is
    what innovation-mode RCA will read (design §3.2, phase 4). The previous
    level is read from the stock's whole series before any window cut, so the
    first fitted period keeps its opening level; the first *loaded* period
    has none and is a missing observation (roadmap S21).

    A Form R stock whose exit rate is implied has no residual to fit: the
    exit rate is whatever closes the identity, so the residual is zero in
    every period by construction. That is refused by name rather than fitted
    as a flat series.
    """
    acc = defn.accumulates
    if acc.exit_rate_source == "implied":
        raise ValueError(
            f"'{target}' accumulates with an exit rate implied from the stock itself "
            f"('{acc.exit_rate}'), so its identity closes by construction and its "
            "residual is zero in every period: there is nothing to fit. Its window "
            "decomposition (RCA) needs no fit. Declare `outflows` to derive the exit "
            "rate from them and keep a residual to fit."
        )
    opening = f"{target}__opening"
    stock = grained.series(target, grain)
    stock = pd.DataFrame({"date": stock["date"], opening: stock[target].shift(1)})
    frame = frame.merge(stock, on="date", how="inner")
    for f in acc.outflows:
        if f not in frame.columns:
            frame = frame.merge(grained.series(f, grain), on="date", how="inner")
    terms = [opening, *acc.inflows]
    formula = " + ".join(terms) + "".join(f" - {f}" for f in acc.outflows)
    parents = [opening, *acc.inflows, *acc.outflows]
    as_formula = defn.model_copy(update={"formula": formula, "parents": parents})
    return frame.sort_values("date").reset_index(drop=True), parents, as_formula


def fit_metric(
    dag: nx.DiGraph,
    data: pd.DataFrame,
    target: str,
    draws: int = NUTS_DRAWS,
    tune: int = NUTS_TUNE,
    inference_method: str = "nuts",
    fit_end: Optional[str] = None,
    chains: int = NUTS_CHAINS,
    random_seed: Optional[int] = None,
    vi_iterations: int = ADVI_ITERATIONS,
) -> FitResult:
    """
    Fit the Bayesian structural time series for one metric.

    In normalized (z-scored) space the model is:

        y[t] = alpha + trend[t] + seasonal[t] + (X @ beta)[t]
               + (I @ beta_intervention)[t] + eps[t]

        trend[t]   =  cumsum(sigma_trend * z[t])         local level (non-centered)
        z[t]       ~  Normal(0, 1)
        sigma_trend~  HalfNormal(0.05)  (or the YAML `trend.sigma`); the level
                      drifts slowly so parents and seasonality carry the movement
        seasonal   =  Fourier sin/cos pairs (2 harmonics per `seasonality` entry)
        beta[i]    ~  prior from YAML, stated in business units and rescaled
        I[:, k]    =  the k-th declared intervention's 0/1 column (roadmap S24):
                      1[t >= date] for a step, 1[date <= t <= until] for a pulse
        beta_intervention[k] ~ its own prior in business units, rescaled by
                      1 / y_std (the column is not z-scored); its own axis,
                      never appended to `beta`
        alpha      ~  Normal(0, 1)   (data is z-scored; the mean is exactly 0)
        eps[t]     ~  Normal(0, sigma_obs)

    How the trend is *computed* depends on the sampler; the model does not
    (roadmap S25, `_level_is_marginalized`). Under NUTS the level is integrated
    out by a Kalman filter (`_kalman_local_level_loglik`, a `pm.Potential`
    compiled on the numba backend), only the parameters are sampled, and
    `trend` is recovered afterwards by forward-filtering backward-sampling
    (`_attach_recovered_level`) — exact conditional draws, written with the
    same name and shape. Under ADVI the level is the explicit non-centered
    walk above, whose unit normals avoid the Neal's-funnel geometry mean-field
    fails on outright, and which PSIS k-hat was measured against. Either way
    `posterior["trend"]` is there, so downstream decomposition reads it
    unchanged.

    Node types:
    - Formula nodes fit the residual (observed - formula(parents)); no beta.
    - Probabilistic nodes regress on their parents, each shifted back by its
      lag from `lags` (in grain steps) and z-scored.
    - Source nodes (no parents) fit trend + seasonality only.

    The fit runs at the node's own declared grain: the target is used natively
    and finer flow/stock parents are resampled up to it, so `t`, lags, and
    seasonality periods are all in grain steps.

    `fit_end` (exclusive): when set, only whole periods that end on/before
    `fit_end` are used, so the model learns the normal-regime relationship
    without the anomalous window it is being asked to explain (for day grain
    this is exactly `date < fit_end`). Normalization and prior scaling then
    follow the filtered rows too. RCA passes `fit_end = analysis_start`.

    Every path refuses a series shorter than `MIN_FIT_PERIODS` whole periods at
    the node's grain, counted after the parent join, the `fit_end` cut and the
    lag trim — the same floor `breakdown doctor` reports readiness against (see
    `_enforce_fit_length`). `run_rca` turns that `ValueError` into a per-node
    `fit_failed` status, so a thin node costs its own attribution and nothing
    else.

    Inference: "nuts" (exact MCMC — the default here and on every orchestrator
    that fits on the caller's behalf), "advi" (mean-field variational
    approximation, an explicit opt-in for triage speed on a wide or day-grain
    tree) or "fullrank_advi" (variational with a full covariance matrix — can represent
    the beta/trend posterior ridge mean-field collapses, and reproduces the
    NUTS interval on small synthetic fits; benchmarked under roadmap S1 and
    NOT adopted as a default, because on real-sized windows the O(d^2)
    covariance over per-period trend latents is slower than NUTS and lands
    far from the posterior with a clean ELBO — see
    knowledge/s1_fullrank_advi_benchmark.md before reaching for it). `tune`
    and `chains` apply to NUTS only; `vi_iterations` (optimizer steps) to the
    two ADVI variants only — full-rank needs roughly 2x mean-field's steps to
    converge even on small fits. The four budgets default to `NUTS_DRAWS` /
    `NUTS_TUNE` / `NUTS_CHAINS` / `ADVI_ITERATIONS` above, which is where
    every orchestrator and route default reads them from too (roadmap C27):
    a fit is a pure function of (DAG, data, target), so the route the caller
    arrived through must not change the answer. `random_seed` makes the fit
    reproducible on
    a given platform/dependency set (RCA and simulate pass a fixed seed so
    their on-demand fits — and hence API responses — are deterministic even
    across empty trace caches; tests seed to kill stochastic flakes).

    Every variational fit is scored with **PSIS k-hat** (Yao et al., 2018;
    roadmap S2) and reports it as `diagnostics["khat"]` / `["khat_status"]`.
    It is a *disclosure*, never a trigger: `inference_method` is a promise
    about which sampler runs, and a function that silently runs a different one
    at 2-20x the cost breaks every caller who asked for the fast path on
    purpose. Measurement (roadmap S2) says mean-field fails the check on
    essentially every real node in this engine — one correlated local-level
    latent per period is not representable by a factorized Gaussian — so the
    honest response was to make NUTS the default everywhere rather than to
    re-fit behind the caller's back. What k-hat buys now is that choosing
    `"advi"` anyway is an informed choice rather than a trap.

    A parent whose column is **constant over the fit window** is dropped from
    the design matrix rather than failing the node (issue #113): a constant
    regressor is not identified and carries no information about the target's
    movement, so leaving it out leaves the posterior on the remaining parents
    unchanged. The drop is logged and recorded on `FitResult.dropped_parents`
    with its reason, and `FitResult.parents` — the `beta`/`beta_raw` axis —
    lists only the parents actually fitted. A node whose parents are *all*
    constant still raises, with a reason that says so. See `_prepare_series`.

    Every fit with two or more regressors is also checked for **parent
    collinearity** (roadmap S4) and reports
    `diagnostics["collinearity_status"]` / `["collinearity"]` /
    `["collinearity_warnings"]`. See `_collinearity_diagnostic`: it says which
    parents the model cannot tell apart, which is the one thing a wide
    posterior on a ridge does not say for itself.

    Returns a `FitResult`. Its trace's posterior includes `beta_raw`
    (= beta / scale): the coefficient on each parent in business units,
    i.e. d(target) per unit change of that parent.
    """
    import pymc as pm
    import pytensor.tensor as pt

    # Before anything is compiled: two cached functions written by different
    # processes can otherwise share a symbol name, and the second one loaded
    # silently runs the first one's code (see `compile_cache`).
    ensure_safe_compile_cache()

    if inference_method not in ("nuts", "advi", "fullrank_advi"):
        raise ValueError(
            f"inference_method must be 'nuts', 'advi' or 'fullrank_advi', got '{inference_method}'"
        )

    parents = list(dag.predecessors(target))
    # The fit runs at the node's own grain: the target native, finer
    # flow/stock parents resampled up, aligned on whole periods.
    grain = fit_grain(dag, target)
    grained = ensure_grained(data)
    data = grained.fit_frame(target, parents, grain)
    defn: MetricDefinition = dag.nodes[target]["definition"]
    if defn.accumulates is not None:
        # Roadmap S26: an accumulating stock fits its identity's residual, the
        # way a fetched formula node does. Everything below then runs the
        # formula path unchanged.
        data, parents, defn = _accumulation_residual_frame(defn, target, grained, data, grain)
    n_joined = len(data)

    if fit_end is not None:
        dates = pd.to_datetime(data["date"])
        cutoff = pd.to_datetime(fit_end)
        # Whole-period-strict: keep only periods that END on/before fit_end,
        # so a coarse period straddling the anomaly can't train the model.
        # For day grain `next_start(d) <= fit_end` is exactly `d < fit_end` —
        # identical to the pre-grain behavior.
        ends = pd.DatetimeIndex([next_start(d, grain) for d in dates])
        data = data.loc[ends <= cutoff].reset_index(drop=True)

    # Roadmap S24 (design §3.3): the node's own regime start. Whole periods
    # *starting* on or after the date — the mirror of the `fit_end` rule, so
    # a coarse period straddling the regime change cannot train the model
    # either. Applied after the `fit_end` cut and before the floor, so a
    # window this leaves too short is refused with the reason naming it.
    fit_start = str(defn.fit_start) if defn.fit_start is not None else None
    if fit_start is not None:
        starts = pd.to_datetime(data["date"])
        data = data.loc[starts >= pd.Timestamp(fit_start)].reset_index(drop=True)

    _validate_columns(data, [target] + parents)

    # Roadmap S21: which periods have a value for this node's likelihood. An
    # undefined period is a missing observation, fitted through rather than
    # refused, imputed or dropped — see `_observation_mask` for the policy on
    # the target and on a parent.
    observed, unobserved_by = _observation_mask(defn, target, parents, data)
    n_unobserved = int((~observed).sum())

    # The floor, enforced on every path — default, `fit_end`, and lagged alike
    # — against the periods the fit will really train on: the observed ones.
    _enforce_fit_length(
        target,
        grain,
        n_joined=n_joined,
        n_windowed=len(data),
        max_lag=max(defn.lags.values(), default=0),
        fit_end=fit_end,
        fit_start=fit_start,
        n_unobserved=n_unobserved,
    )

    y, X, scale, y_mean, y_std, x_stds, dates, fitted_parents, dropped_parents = _prepare_series(
        defn, parents, data, target, observed=observed
    )
    _enforce_unobserved_share(target, grain, dates, observed, unobserved_by)
    unobserved_record, unobserved_warnings = _unobserved_record(
        target, grain, dates, observed, unobserved_by
    )
    # `None` when every period was observed, and every path below then runs
    # exactly the computation it ran before S21. Otherwise the boolean mask
    # the filter, the state sampler, the explicit latent's likelihood and the
    # posterior predictive check all read.
    mask = observed if n_unobserved else None
    # From here on `fitted_parents` is the parent axis: `parents` minus any
    # column `_prepare_series` dropped for zero variance (issue #113), in the
    # same order. The design matrix, the collinearity check, the `beta_{p}`
    # variables, the sign check and `FitResult.parents` all read it, so a
    # dropped parent cannot shift a sibling's column index in one of them and
    # not another.
    t = np.arange(len(y))

    # Roadmap S24: the declared interventions' 0/1 columns over the fitted
    # dates. A separate block with a separate coefficient axis — see
    # `FitResult.interventions` for why it is never appended to `X`.
    X_iv, fitted_ivs, intervention_records, dropped_interventions = _intervention_columns(
        defn, dates, grain, target
    )

    # S20's disclosure half: the observation model is Gaussian, and a series
    # that is exactly zero for a large share of its fit window (a seasonal
    # business's off-season, a spiky count) is the one misspecification that
    # used to pass with `fit_quality: "ok"` and nothing anywhere saying
    # otherwise — the ELBO check only says the optimizer stopped. Detected on
    # the *raw* series (normalization moves the zeros), warned at fit time,
    # and carried on the payload as `likelihood_warnings` so the reader of the
    # number sees it, not only the reader of the log.
    # A negative binomial has zeros in its support, so the Gaussian's warning
    # does not apply to it; the posterior predictive check on `min` is what
    # speaks if the zeros are more than the count model generates.
    # Over the observed periods: an undefined one is not a zero.
    likelihood_warnings = (
        []
        if defn.likelihood == "negative_binomial"
        else _zero_inflation_warnings(
            data[target].to_numpy(dtype=float)[len(data) - len(y) :][observed], target, grain
        )
    )

    # Seasonality periods are in grain steps; a period the data can't cover
    # twice is unidentifiable (composes with the 1.1 hardening work).
    seasonality_warnings = []
    for s in defn.seasonality:
        if len(y) < 2 * s.period:
            msg = (
                f"Seasonality '{s.name}' (period {s.period} {grain}s) on '{target}' "
                f"is unidentifiable: only {len(y)} fitted {grain} periods "
                f"(need >= {2 * s.period})."
            )
            seasonality_warnings.append(msg)
            logger.warning(msg)
        # Distinct from the shortage above: this one is a property of the
        # period itself, so more data will never fix it. Say so, because the
        # fitted component is narrower than the YAML implies.
        dropped = [k for k in _HARMONICS if k not in identifiable_harmonics(s.period)]
        if dropped:
            msg = (
                f"Seasonality '{s.name}' (period {s.period} {grain}s) on '{target}': "
                f"harmonic(s) {dropped} dropped as unidentifiable at this period "
                f"(Nyquist requires 2k < period); fitted with harmonic(s) "
                f"{list(identifiable_harmonics(s.period))}."
            )
            seasonality_warnings.append(msg)
            logger.warning(msg)

    # Roadmap S4, computed before the sampler runs rather than after: it is a
    # property of the design matrix, not of the trace, and a reader watching
    # the log deserves to know the split is unstable *before* waiting out the
    # fit that will report it.
    #
    # The interventions enter the same check beside the parents (roadmap
    # S24): a declared `flip` step and a `flip_comms` parent that is zero
    # except at flips are exactly the pair a reader must not read separately,
    # and the check already knows how to say so. Correlation and VIF are
    # scale-free, so the 0/1 columns join the z-scored ones as they are.
    design_blocks = [b for b in (X, X_iv) if b is not None]
    # Over the observed rows (S21): the placeholder zeros at an unobserved
    # period are not regressor values and must not enter a correlation.
    design = np.column_stack(design_blocks)[observed] if design_blocks else None
    design_names = list(fitted_parents) + [r["name"] for r in intervention_records]
    collinearity, collinearity_warnings = _collinearity_diagnostic(
        design, design_names, target, grain
    )

    # Roadmap S25: on the NUTS path the level is integrated out by a Kalman
    # filter and recovered after sampling; the ADVI variants keep the explicit
    # latent. Same model either way — see `_level_is_marginalized`.
    # Roadmap S20: a declared non-Gaussian likelihood keeps the explicit latent
    # on every sampler, and is refused here if the series is outside its support.
    likelihood = defn.likelihood
    marginalized = _level_is_marginalized(inference_method, likelihood)
    if likelihood != "gaussian":
        if defn.formula and parents:
            raise ValueError(
                f"'{target}' declares `likelihood: {likelihood}` on a formula node, "
                "whose fit is on a signed residual. Drop the `likelihood`."
            )
        # The fetched values themselves, not `y * y_std + y_mean`: the round
        # trip through normalization turns an exact 0 into -8.9e-16, which is
        # outside a count's support. The lag trim drops leading rows only.
        y_raw = data[target].to_numpy(dtype=float)[len(data) - len(y) :]
        _check_likelihood_support(likelihood, y_raw[observed], target)

    # Roadmap S8: which trend this node carries. One function decides.
    kind = trend_kind(dag, target)

    with pm.Model() as model:
        trend_sigma_prior = defn.trend.sigma if defn.trend else 0.05
        sigma_trend = pm.HalfNormal("sigma_trend", trend_sigma_prior)
        if kind == TREND_LOCAL_LINEAR:
            # A slope innovation under a tight prior, so the slope shrinks
            # toward a constant drift. `slope_sigma: 0` is that limit exactly:
            # no `sigma_slope` variable, the innovation variance a literal 0.
            slope_sigma_prior = defn.trend.slope_sigma if defn.trend else _DEFAULT_SLOPE_SIGMA
            sigma_slope = (
                pm.HalfNormal("sigma_slope", slope_sigma_prior)
                if slope_sigma_prior > 0
                else pt.zeros(())
            )
        if not marginalized:
            trend_z = pm.Normal("trend_z", 0.0, 1.0, shape=len(y))
            if kind == TREND_LOCAL_LINEAR:
                # The explicit form of the same model, non-centered like the
                # level: `slope_prev[t]` is the slope *entering* period `t`
                # (`slope[t-1]`, starting from its prior draw), which is what
                # `level[t]` adds — the timing the Kalman filter integrates.
                slope0 = _SLOPE0_SD * pm.Normal("trend_slope0_z", 0.0, 1.0)
                if slope_sigma_prior > 0:
                    slope_z = pm.Normal("trend_slope_z", 0.0, 1.0, shape=len(y))
                    slope = slope0 + pt.cumsum(sigma_slope * slope_z)
                    slope_prev = pt.concatenate([slope0[None], slope[:-1]])
                    pm.Deterministic("trend_slope_end", slope[-1])
                else:
                    slope_prev = slope0
                    pm.Deterministic("trend_slope_end", slope0)
                trend = pm.Deterministic("trend", pt.cumsum(slope_prev + sigma_trend * trend_z))
            else:
                trend = pm.Deterministic("trend", pt.cumsum(sigma_trend * trend_z))
        seasonal = _seasonal_component(defn.seasonality, t)
        regression = _regression_component(defn, fitted_parents, X, scale)
        intervention = _intervention_component(fitted_ivs, X_iv, y_std)

        alpha = pm.Normal("alpha", mu=0, sigma=1.0)
        if likelihood != "negative_binomial":
            sigma_obs = pm.HalfNormal("sigma_obs", 1.0)
        mean_fn = alpha + seasonal + regression + intervention
        if not marginalized:
            # Roadmap S21: the explicit latent keeps a level state at every
            # period and its likelihood is restricted to the observed ones —
            # `mu[obs]`, `y[obs]` — which is the model the masked filter
            # integrates. The full-spine mean is indexed, never the spine.
            obs_idx = np.flatnonzero(observed) if mask is not None else slice(None)
            mu_obs = (mean_fn + trend)[obs_idx] if mask is not None else mean_fn + trend
        if marginalized:
            # No observed node: the likelihood of `y` with the level summed
            # out enters as a potential on the residual the level must explain.
            residual = pt.as_tensor(y) - mean_fn
            pm.Potential(
                "level_marginal_loglik",
                _kalman_local_linear_loglik(
                    residual, sigma_trend, sigma_slope, sigma_obs, observed=mask
                )
                if kind == TREND_LOCAL_LINEAR
                else _kalman_local_level_loglik(residual, sigma_trend, sigma_obs, observed=mask),
            )
        elif likelihood == "gaussian":
            pm.Normal("obs", mu=mu_obs, sigma=sigma_obs, observed=y[obs_idx])
        elif likelihood == "mean_scaled_gaussian":
            # Same mean, same units; the sd grows with sqrt(mean).
            mu_raw = y_mean + y_std * mu_obs
            pm.Normal(
                "obs",
                mu=mu_obs,
                sigma=_mean_scaled_sigma(sigma_obs, mu_raw, y_mean, pt),
                observed=y[obs_idx],
            )
        else:
            # Counts live on the raw scale; the mean is the same additive mean
            # mapped back to it (identity link, see the S20 block above).
            mu_raw = y_mean + y_std * mu_obs
            nb_overdispersion = pm.HalfNormal("nb_overdispersion", 1.0)
            pm.NegativeBinomial(
                "obs",
                mu=_positive_mean(mu_raw, y_mean, pt),
                alpha=_nb_alpha(nb_overdispersion),
                observed=np.rint(y_raw[obs_idx]).astype("int64"),
            )
        # What NUTS actually samples — the set R-hat and ESS are computed over
        # (roadmap S25 §2.3 item 4). Read before `trend` is attached, and by
        # name, so a recovered state can never count as a sampled parameter.
        sampled = [rv.name for rv in model.free_RVs]

        logger.info(
            "Sampling metric '%s' method=%s draws=%d tune=%d fit_end=%s",
            target,
            inference_method,
            draws,
            tune,
            fit_end,
        )
        if inference_method in ("advi", "fullrank_advi"):
            approx = pm.fit(
                n=vi_iterations,
                method=inference_method,
                progressbar=False,
                random_seed=random_seed,
            )
            trace = approx.sample(draws=draws, random_seed=random_seed)
            diagnostics = _advi_diagnostics(
                approx, method=inference_method, target=target, random_seed=random_seed
            )
        else:
            preload_forkserver_modules()
            trace = pm.sample(
                draws=draws,
                tune=tune,
                target_accept=(
                    _EXPLICIT_SLOPE_TARGET_ACCEPT
                    if kind == TREND_LOCAL_LINEAR and not marginalized
                    else 0.9
                ),
                chains=chains,
                random_seed=random_seed,
                # Roadmap S25: the Kalman scan needs the numba backend; under
                # the default C backend it is ~3x slower than the latent it
                # replaced (see `_kalman_local_level_loglik`).
                #
                # A declared non-Gaussian likelihood (roadmap S20) stays on the
                # default backend for now. numba was measured 1.4-1.5x faster
                # for its explicit latent too (White Cube `sessions`, 772
                # days: 63-75s against 45-47s, same seed), but it is not the
                # same sampler run: on the planted count world of
                # `tests/test_likelihoods.py` the divergence count went from 8
                # to 21 and `fit_quality` to "suspect". Adopting it wants that
                # understood first, and is the cheapest speed-up left here.
                **({"compile_kwargs": {"mode": "NUMBA"}} if marginalized else {}),
            )
            diagnostics = _nuts_diagnostics(trace, draws, chains, var_names=sampled)
            if marginalized:
                _attach_recovered_level(trace, y, X, defn, t, X_iv, random_seed, kind, mask)

        # Roadmap S3, inside the model context because that is the only place
        # `sample_posterior_predictive` can run — and computed here for every
        # method, because misspecification is a property of the model, not of
        # how its posterior was approximated.
        y_rep, mu_draws, ppc_reason = _posterior_predictive_draws(
            pm,
            trace,
            X,
            defn,
            t,
            random_seed=random_seed,
            X_iv=X_iv,
            marginalized=marginalized,
            likelihood=likelihood,
            y_mean=y_mean,
            y_std=y_std,
            observed=mask,
        )

    # Roadmap S21: the replicates and the mean come back over the observed
    # periods only, and the check compares them with the observed values —
    # an unobserved period has no data for a model to reproduce.
    ppc, ppc_warnings = (
        _ppc_diagnostic(y[observed], y_rep, mu_draws, target, grain)
        if ppc_reason is None
        else _ppc_unavailable(target, ppc_reason)
    )

    # Roadmap S10, from the same draws and before they go out of scope. The
    # verdict above is a summary of this; keeping both means the reader who is
    # told `min` failed at p = 0.016 can also see which periods it failed on.
    # When the draws themselves could not be produced there is no band either,
    # and the absent band is `None` with `ppc_status: "unavailable"` beside it
    # saying why — an unchecked model, never an empty chart (rule 3).
    ppc_band = (
        _ppc_band(
            y,
            y_rep,
            dates,
            y_mean,
            y_std,
            bool(defn.formula and parents),
            target,
            observed=mask,
        )
        if ppc_reason is None
        else {"reason": ppc_reason}
    )

    if diagnostics["fit_quality"] == "suspect":
        logger.warning("Fit for '%s' is suspect: %s", target, diagnostics)
    if seasonality_warnings:
        diagnostics["seasonality_warnings"] = seasonality_warnings
    if likelihood_warnings:
        diagnostics["likelihood_warnings"] = likelihood_warnings
    # Roadmap S21. The observed-period count rides on every fit, so "fitted
    # on all of its periods" is a statement the payload makes rather than one
    # the reader infers from a missing key. The block and its sentence ride
    # only when something was unobserved. Neither moves `fit_quality`: a fit
    # through missing periods is a correct fit that is honestly less sure
    # where the series is dark — the reason collinearity leaves the gate
    # alone — and its intervals already say so. What the reader needs is the
    # count, because a fit on 60 of 100 periods is not a fit on 100.
    diagnostics["n_periods"] = int(len(y))
    diagnostics["n_observed"] = int(observed.sum())
    if unobserved_record is not None:
        diagnostics["unobserved"] = unobserved_record
        diagnostics["unobserved_warnings"] = unobserved_warnings
    if likelihood != "gaussian":
        # Roadmap S20. Only on a node that declared one, so a Gaussian fit's
        # diagnostics are what they were. `level` says which of the two
        # computations of the same local level this fit used: the declared
        # likelihood rules out the exact Kalman marginalization, so the level
        # was sampled as an explicit per-period latent, which is slower.
        diagnostics["likelihood"] = likelihood
        diagnostics["level"] = "explicit_latent"

    # Roadmap S4. `collinearity_status` rides along whenever there was
    # something to check — including `"ok"`, which is the point: on a node with
    # two or more parents the absence of a warning has to be distinguishable
    # from the absence of a check. `fit_quality` deliberately does *not* move
    # on this. A collinear design does not make the fit wrong; the fit is
    # correct and correspondingly unsure, and telling the reader not to trust
    # it would be the opposite of the truth. What is unsafe is reading one
    # parent's number on its own, which is what the warnings say.
    if collinearity is not None:
        diagnostics["collinearity_status"] = collinearity["status"]
        diagnostics["collinearity"] = collinearity
        if collinearity_warnings:
            diagnostics["collinearity_warnings"] = collinearity_warnings

    # Roadmap S3. Like S4's block, this rides along whenever the check ran at
    # all — `"ok"` included, because on a fitted node the absence of a warning
    # has to be distinguishable from the absence of a check.
    #
    # Whether it moves `fit_quality` is the one design question this item had
    # to answer with a measurement rather than a preference, and the answer is
    # `severe` does and `moderate` does not. The roadmap row asked for the
    # `fit_quality` channel, and for the strong band that is right: a model
    # that cannot generate its own data is not a fit whose intervals mean what
    # they say, which is exactly the two-valued gate consumers branch on. But
    # four statistics per node cross a `moderate` band often enough on honest
    # fits that wiring that band to the gate would make `suspect` the common
    # case and drain it of meaning — the same spray argument that set the
    # bands wide. So `moderate` speaks in its own channel and leaves the gate
    # alone, and `unavailable` never moves it: an unchecked model is not a
    # failed one (the rule S22 applied to k-hat's borderline band).
    if ppc is not None:
        # Roadmap S24: the replicates were drawn from a mean function that
        # contains the declared steps, so a pass is evidence about the
        # residual regime, not about the steps, whose size the model was told.
        # Named on the block (an empty list on a node that declares none), so
        # the verdict carries what it was conditioned on.
        ppc["conditioned_on_interventions"] = [r["name"] for r in intervention_records]
        diagnostics["ppc_status"] = ppc["status"]
        diagnostics["ppc"] = ppc
        if ppc_warnings:
            diagnostics["ppc_warnings"] = ppc_warnings
        if _ppc_moves_fit_quality(ppc["status"]):
            diagnostics["fit_quality"] = "suspect"
            logger.warning(
                "Fit for '%s' is suspect: the posterior predictive check failed on %s",
                target,
                [s["statistic"] for s in ppc["statistics"] if s["status"] == "severe"],
            )

    # Declared-direction check: expected_signs is not a prior, so the fit is
    # free to contradict it — but when it does, say so loudly. The classic
    # cause is a scale-confounded level-on-level edge (both series grow with
    # the business), where the learned sign answers a different question than
    # the author meant.
    if defn.expected_signs and (X is not None or X_iv is not None):
        sign_warnings = []
        # Two axes, one rule (roadmap S24): the parents on `beta_raw`, the
        # interventions on `beta_intervention_raw`, each read against its own
        # fitted list so a dropped entry cannot shift a neighbour's column.
        checks = []
        if X is not None:
            arr = trace.posterior["beta_raw"].values.reshape(-1, len(fitted_parents))
            checks += [("Parent", p, "beta_raw", arr[:, i]) for i, p in enumerate(fitted_parents)]
        if X_iv is not None:
            arr_iv = trace.posterior["beta_intervention_raw"].values.reshape(
                -1, len(intervention_records)
            )
            checks += [
                ("Intervention", r["name"], "beta_intervention_raw", arr_iv[:, i])
                for i, r in enumerate(intervention_records)
            ]
        for what, name, var, samples in checks:
            expected = defn.expected_signs.get(name)
            if expected is None:
                continue
            p_expected = float(
                (samples > 0).mean() if expected == "positive" else (samples < 0).mean()
            )
            if p_expected < 0.10:
                msg = (
                    f"{what} '{name}' on '{target}': declared {expected} effect, but "
                    f"P({var} {'>' if expected == 'positive' else '<'} 0) = "
                    f"{p_expected:.2f} (posterior mean {float(samples.mean()):.4g}) — "
                    "the learned direction contradicts the declaration. "
                    + (
                        "Check for scale confounding (e.g. regress rates on rates "
                        "instead of levels on levels; see docs/model.md)."
                        if what == "Parent"
                        else "Check the date: a step dated a period late or early "
                        "reads the wrong regime as the shift (see docs/model.md)."
                    )
                )
                sign_warnings.append(msg)
                logger.warning(msg)
        if sign_warnings:
            diagnostics["sign_warnings"] = sign_warnings

    return FitResult(
        trace=trace,
        target=target,
        parents=fitted_parents if X is not None else [],
        y_mean=y_mean,
        y_std=y_std,
        x_stds=x_stds,
        dates=dates,
        inference_method=inference_method,
        fit_end=fit_end,
        grain=grain,
        diagnostics=diagnostics,
        ppc_band=ppc_band,
        dropped_parents=dropped_parents,
        interventions=intervention_records,
        dropped_interventions=dropped_interventions,
        fit_start=fit_start,
        trend_kind=kind,
        likelihood=likelihood,
        observed=observed,
    )
