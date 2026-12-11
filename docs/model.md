# The model, its assumptions, and how to read the results

This page is for the person interpreting breakdown's output. It states exactly
what is fitted, the assumptions behind it, and the caveats that matter when you
read an attribution. No PyMC knowledge required.

The [statistics white paper](../knowledge/statistics_whitepaper.md) has the
*why* underneath: why each model was chosen, its strengths and weaknesses,
cited sources, and an assessment of the engine's overall statistical rigor.

## What gets fitted

Every metric in the tree can be fitted with a Bayesian structural time series
(BSTS). All series are z-scored (mean 0, sd 1) before fitting; results shown in
business units are converted back afterward. In normalized space:

```
y[t] = α + trend[t] + seasonal[t] + regression[t] + intervention[t] + ε[t]
```

| Term | What it is | Prior |
|---|---|---|
| `α` | intercept | Normal(0, 1). The data is z-scored, so its mean is exactly 0 |
| `trend[t]` | local level: a random walk (`trend[t] = trend[t−1] + η[t]`, `η ~ Normal(0, σ_trend²)`, starting from 0) that absorbs slow drift | step size σ_trend ~ HalfNormal(0.05) by default, set by the YAML `trend.sigma` |
| `seasonal[t]` | 2 sin/cos Fourier pairs per `seasonality` entry | coefficients ~ Normal(0, 1) |
| `regression[t]` | `Σᵢ βᵢ · xᵢ[t]` over the metric's parents | from your YAML `priors`, else Normal(0, 1) in normalized space |
| `intervention[t]` | `Σₖ δₖ · 1ₖ[t]` over the metric's declared `interventions` — a known 0/1 column per dated step or pulse, on its own coefficient axis | from each entry's `prior`, in the metric's own units (the column is not z-scored), else Normal(0, 1) in normalized space |
| `ε[t]` | observation noise | sd ~ HalfNormal(1) |

**The noise term can be declared per metric.** `ε[t]` above is the default:
Gaussian, with one standard deviation for the whole fitted history. A metric
may declare [`likelihood`](yaml-reference.md#likelihood) to replace it with a
negative binomial (whole-number counts) or a Gaussian whose variance is
proportional to the mean. Both keep the mean on the left exactly as written,
on the same additive scale, so `α`, `trend`, `β` and every coefficient read
as they do on a Gaussian node; what changes is that the noise grows with the
level. See [the observation model](#the-observation-model-noise-that-grows-with-the-level).

**How the trend is computed depends on the sampler, and the model does not.**
Under NUTS (the default) the level is **integrated out**: a Kalman filter
computes the likelihood with every possible level path summed over, NUTS
samples only the handful of parameters (α, β, σ_trend, σ_obs, the seasonal and
intervention coefficients), and the `trend` you see is then drawn exactly from
its posterior given each of those draws (forward-filtering backward-sampling).
That is the same posterior as sampling one latent per period directly —
measured to agree within Monte-Carlo error — at a fraction of the cost, and
without the divergences a long, coupled latent used to cause. Under the ADVI
opt-in the level is sampled explicitly, with a **non-centered**
parameterization (unit normals scaled by `σ_trend`) to avoid the funnel
geometry that makes a centered random walk unreliable for variational
inference; PSIS k̂ (limitation 6) is measured against that form. The
default step-size prior is deliberately
tight (HalfNormal(0.05)): the level should drift slowly, so parents and
seasonality explain the movement instead of a flexible trend absorbing it.
Loosen it per metric with `trend: {sigma: ...}` when a node genuinely has fast
level changes the parents don't capture.

**A trend with a slope, per metric (opt-in).** A local level has no momentum:
its forecast is its last fitted value, however steadily the metric has been
climbing. For a metric that grows on its own — typically a source metric with
no parents to carry the growth — declare `trend: {kind: local_linear}`. The
trend then has two states, a level and a slope:

```
trend[t] = trend[t−1] + slope[t−1] + η[t],   η ~ Normal(0, σ_trend²)
slope[t] = slope[t−1] + ζ[t],                ζ ~ Normal(0, σ_slope²)
```

`σ_slope ~ HalfNormal(0.001)` by default (the YAML `trend.slope_sigma`), tight
enough that the slope behaves like a slowly revised constant drift;
`slope_sigma: 0` makes it exactly constant. The slope before the first fitted
period has a wide Normal(0, 0.1) prior, so the data sets it. Under NUTS both
states are integrated out by a two-state Kalman filter and recovered
afterwards, exactly as the level is; the fit keeps the per-period `trend` and
the slope at the last fitted period.

Two things change for a metric fitted this way. Its forecast is no longer
flat — `k` periods past the fit it is `trend[last] + k · slope[last]` — and
RCA's `components.trend` uses that forecast, so steady growth across the
analysis window is reported as trend rather than left in `unexplained`. And
the slope is one more place a child's movement can go instead of to a parent:
on a metric whose parent grows with it, the slope and β compete for the same
drift (limitation 3). That is why the local level stays the default.

What it costs, measured on the White Cube demo tree (32 clean weekly windows
per metric; `knowledge/innovation_rca_design.md` §6.2): a fit with a slope
takes two to three times as long, and the slope's own scale is the
slowest-mixing parameter in it, so check `fit_quality` and the ESS. It fixed
the forecast bias on a growing stock and reduced it on growing source flows.
On rates it made the forecast worse, by extrapolating a drift that did not
continue — do not declare it on a rate without a reason.

The three node types use this differently:

- **Source metrics** (no parents): trend + seasonality only. Fitting one is
  useful mainly to see its decomposition.
- **Probabilistic metrics**: parents enter as regressors. Each parent's series
  is shifted back by its `lags` entry (if any) before fitting, and the first
  `max(lags)` rows are dropped so everything aligns.
- **Formula metrics**: the formula is treated as exact, so there are no β's to
  learn. The BSTS is fitted to the **residual** `observed − formula(parents)`,
  which captures whatever the identity doesn't explain (data noise, definition
  drift). With `lags`, the identity is cohort-aligned, `A[t] = f(parents
  shifted back by their lags)`, and both the residual and the Shapley
  attribution read each lagged parent from correspondingly shifted windows.

### Declared interventions: a step the author dates and the model sizes

The local level above cannot take a step. Its increments are
`σ_trend · z[t]` with `σ_trend ~ HalfNormal(0.05)` in z-scored space, so a
level change of one series SD in one period would need `z[t] ≈ 20`. The
posterior does not do that. It spreads the change over many periods by
inflating `σ_trend`, inflates `σ_obs` when the step is large against that,
and — where a parent moved on the same date — pushes the level change onto
that parent's β. Measured on a synthetic world (roadmap S24, re-measured under
S25): an undeclared step of about two series SD inflated `σ_trend` some 40×,
widened β's interval 2.5× (4.5× at twice the size) and pulled its mean off the
truth, and at twice the size inflated `σ_obs` 1.65×; with a parent that co-stepped on the same date, β came out at
0.94 against a truth of 0.5.

A metric whose history has such steps — price tiers, an on-sale day, a policy
change — can **declare them** (`interventions:` in the YAML reference). Each
becomes a known 0/1 regressor with one coefficient on its own axis,
`beta_intervention_raw`, which is the step's size in the metric's units. The
division of labour is the whole design: **the author dates the step; the
engine sizes it.** A model free to place steps wherever the data suggested
would reproduce anything, and every step it placed would be a finding the
tree's author never asserted — the same reason the DAG is declared rather than
discovered. Automatic changepoint detection is deliberately out.

Three consequences to read the output by.

- **A declared step is a claim the posterior predictive check does not test.**
  The replicates are drawn from the mean function *with* the steps, so a node
  whose only misspecification was a declared step now passes — and
  `ppc.conditioned_on_interventions` names the steps it was conditioned on. A
  pass is evidence about the residual regime, not about the steps, whose size
  the model was told. `fit_quality` is not downgraded by their presence.
- **In an RCA the step is its own term.** Each fitted intervention reports its
  coefficient times its `window_delta` — the fraction of analysis-window
  periods it was on minus the fraction of reference-window periods — with a
  credible interval from the coefficient's posterior (the dates are facts, not
  samples, so nothing is bootstrapped), and enters the identity
  `unexplained = gap − Σ contributions − trend − seasonal − Σ interventions`.
  It is not in `ranked_causes` (there is nothing to drill into) and not in
  `components` (trend and seasonal are nobody's fault; a flip is somebody's
  decision). A step entirely before both windows reports `estimate: 0` with no
  interval and `ci_status: "indicator_unchanged"`: it moved the gap by nothing
  while still being what fixed the fit.
- **An intervention with no instance in the fit window is dropped, by name.**
  RCA fits strictly before the analysis window, so a flip that happens only
  inside the window you are analysing is a constant column, not identified,
  and lands on `dropped_interventions` with a reason. Its effect is then in
  `unexplained` or in the parents that moved with it — which is the finding
  RCA exists to report, not a defect. The step-in-the-history problem above
  and the step-in-the-analysis-window question are different things, and the
  term addresses only the first.

Two knobs beside it. **`fit_start`** cuts one node's fit to whole periods on
or after a date — the per-node form of `--start-date` — for a regime change
you would rather not model at all; the default reference window will not start
before it, and a reference you choose that does is settled before anything is
fitted — a 422 when the node is the target, and otherwise that one node
reporting `reference_before_fit_window` without a split while the rest of the
tree answers. **`learn_from: window`** is the opt-in exception for sizing a
one-off from the event itself: when the analysis window contains the
intervention, that node's RCA fit is extended *through* the
intervention's periods with the indicator in the design, which is Box and
Tiao's (1975) intervention analysis and a different estimator from RCA's, with
a different claim attached. The payload states it: `interventions[].claim`
says the estimate is the shift coincident with that date, not separable from
anything else dated the same; `fit_window.extended_for` says the node's other
coefficients were fitted on a window containing the anomaly; and the interval
does not include forecast uncertainty about the regime it stepped from
(roadmap 3.4/S16). It is per intervention and per node, never the default.
The exception applies only to the analysis that contains the event: a
`learn_from: window` step dated before the analysis window is already in
history and is sized from history like any other, a step or pulse dated
after it is dropped by name, and in neither case does the fit see the
analysis window — `fit_window.extended_for` is empty exactly when it did not.

A declared intervention enters the collinearity check beside the parents. A
`flip` step and a `flip_comms` parent that is zero except at flips will be
flagged `high`, correctly: which of them "caused" the step is not a
determined quantity, and the payload says so rather than splitting it.

## Grain: what one observation is

Every node declares a natural `grain` (`day`, `week`, `month`; default day)
and a `kind` (`flow` sums over time, `stock` takes the last value, `rate`
recomputes from its components as `Σnumerator / Σdenominator`, never an average
of per-period ratios). **A node is fetched, fitted, and attributed at
its own grain, never below it.** This is a statistical statement, not a
formatting one: a monthly snapshot forced onto a daily spine is 30 identical
rows carrying one observation of information. The posterior it produces is
spuriously tight, and per-day ratios on low-volume days are noise the
bootstrap then has to paper over. At the natural grain, fewer observations
per fit is the *honest* posterior width.

Consequences to keep in mind when reading results:

- `t`, lags, and seasonality periods are all **grain steps** of the node
  (`period: 7` is weekly on a daily node and seven months on a monthly one).
- Finer **flow/stock parents are resampled up** to the node's grain (sum /
  last) before fitting or attribution; a weekly identity over a daily flow
  uses the weekly *sum*. Rates never auto-resample; declare them at the
  grain they're consumed at.
- A stock's **own** series is aggregated by the provider, not by `kind`, so a
  `kind: stock` declared coarser than its source is **refused at load** when
  the provider would sum, count or average its snapshots over each period (a
  weekly sum of daily MRR is about 7x the level). Declare it at its source's
  grain and breakdown takes the last value per period for any coarser node.
  Where breakdown cannot see the provider's definition (dbt Cloud, or a
  MetricFlow project whose manifest is not on disk) the node is loaded with a
  warning naming it. A `count_distinct` stock is accepted: it reports
  entities active at any point in the period, slightly above the closing
  level, never a multiple of it. See
  [A stock the provider would add up](yaml-reference.md#a-stock-the-provider-would-add-up).
- **Windows snap per node** to the whole periods fully inside the requested
  dates; each node reports its `effective_windows`, and a node whose window
  holds no whole period is reported with `status: "window_shorter_than_grain"`
  (its `status_reason` names the grain) rather than failing the analysis. The
  one exception is the RCA **target**: with no whole period there, nothing can
  be attributed anywhere, so that case is refused before any fitting, with the
  grain and the most recent whole period the data holds named in the error. Two
  further statuses say a node was *not analyzed*, and both carry a
  `status_reason` naming the cause. Read them as gaps in the analysis, never as
  "nothing happened here". `"fit_failed"` means the node's model could not be
  fitted: the node's own series has no variance across the fit window, or
  *every* one of its parents is constant there, or more than half the window
  is [undefined](#fitting-through-undefined-periods). (A single constant
  parent — an unlaunched feature, a stock held flat, a seasonal business's
  off-season — no longer fails the node; it is
  [dropped from the fit](#a-parent-that-does-not-move) and named on the
  node's `dropped_parents`. A few undefined periods no longer fail it either:
  the fit runs through them.)
  `"attribution_failed"` means a formula node whose exact decomposition is not
  a finite number, in practice a zero denominator on some period in the window.
  An `attribution_failed` node still reports its own `baseline`, `actual` and
  `gap`, because those come from the data rather than the model; what is
  missing is the *split*, not the movement.
  Neither takes the rest of the tree down. Fits need ≥ 10 whole *observed*
  periods (a period with no value does not count toward the floor), so monthly
  nodes want roughly a year of history. **Treat that as a hard floor, not a
  recommendation.** A monthly node fit on ~12 periods is where every weakness in
  this document lands at once: the model carries one latent trend state per
  observation, so it is estimating more latent parameters than it has data
  points; a 2–3 month analysis window sits in the bootstrap's least reliable
  regime (see "Uncertainty" below); the block length for month grain is already
  the smallest it can be; and the trend is held flat across months rather than
  days. Monthly nodes are supported and the numbers are real, but read their
  intervals as the loosest in the tree, not the tightest.
- **Gaps are mean-per-period at each node's own grain.** In a mixed-grain
  tree, raw gaps of different-grain nodes are not comparable; compare
  `share_of_gap` and `ranked_causes` scores instead.
- Partial edge periods are dropped, never zero-filled, so a coarse metric's
  series can end before the raw data window does; the trend's flat forecast
  for a monthly node sits at the last *whole month* before the analysis
  window, which can be weeks before the anomaly.
- **A `flow` metric that starts partway into the loaded window is filled with
  zeros before its first row**, and those zeros are indistinguishable from
  measured ones once they reach the fit. This is the one fill the engine
  performs that is a *judgement* rather than a fact. A metric that did not
  exist yet is not a metric that was zero, so the fill is logged with the
  periods it invented, and you should read that warning. The fit trains on the invented
  periods, which gives the node a level shift and a trend it never had, and RCA
  can then rank it as a cause. If a node launched mid-window, the honest fix is
  a later `--start-date` for the tree, or a window that begins where the metric
  does. (`stock` refuses instead, since it has nothing to carry backwards.
  `rate` neither fills nor refuses: see below.)

### Rates over undefined periods

A rate whose denominator is genuinely zero in a period, because nobody churned
that week or nothing was on sale that day, has **no value** there. It is not
low, and it is not zero: `0/0` is undefined, and the canonical semantic-layer
idiom (`num / nullif(den, 0)`) returns NULL for exactly this reason. breakdown
carries that through rather than inventing a number, and the same
representation stands for a period the source simply never returned, because a
provider cannot tell the two apart. What it *can* do, once the rate declares
its `denominator`, is classify them after the fetch: denominator zero is a
fact, denominator non-zero is a missing value. The startup log says which.

The policy at each consumer, stated once:

| Consumer | Policy |
|---|---|
| **The window aggregate** | A window's rate is `Σnumerator / Σdenominator`, which equals the *denominator-weighted* mean of the per-period rates. A period with a zero denominator contributes to neither sum, so it drops out and the window rate stays well-defined where the per-period rate is not. This is the same rule `resample_up` has always enforced in the time direction ("recompute from components, never average daily ratios"), now applied to the window. |
| **A rate with no declared `denominator`** | Falls back to the plain average of its *defined* periods. That is the pre-1.11 number and it is wrong whenever the denominators differ, so declare one wherever you can establish it. It stays a fallback rather than a parse error because some rates genuinely have none: a *median* load time is not `Σnum / Σden` for any pair of series, and a mean duration whose cohort is not a metric in the tree has no weight to offer. A wrong denominator publishes a confident wrong number; no denominator publishes this, disclosed. Every such node is named in the startup log and by `breakdown doctor`. |
| **Which of those two a number is** | Said in the payload, not left to be inferred. Every rate node carries `window_aggregate`: `components` (the real `Σnumerator / Σdenominator`), or one of `period_mean_none_exists` / `period_mean_undeclared` / `period_mean_weights_unavailable`. The arithmetic is the same in all three; they are three different facts about the world. A metric that *has* no denominator ([`no_denominator:`](yaml-reference.md#grains)) is reporting the only number that exists for it, and must not read as a tree somebody forgot to finish; `window_aggregate_reason` carries the author's own words for why. The UI prints the distinction as a label rather than a tooltip ("period means — no component aggregate exists"), because the exported report has no hover. This holds on every surface that reads the number: RCA and `/shapley` responses, and a fitted what-if's rate baselines (`POST /simulate`), which are the same window arithmetic. |
| **The what-if baseline** | Computed by the same rule (`Σnumerator / Σdenominator` over the baseline window), labelled the same way, and **refused loudly** when every period of the baseline window is undefined, because unlike RCA there is no per-node degrade worth having: a scenario's deltas propagate, so a baseline that does not exist poisons everything downstream of it. The same reasoning refuses any scenario whose arithmetic produces a non-finite number (422 naming the nodes) rather than encoding it. |
| **A window with no defined period at all** | The node has no value: `status: "undefined_over_window"`, with `baseline`/`actual`/`gap` all null rather than a fabricated number. |
| **The fit** | **Fitted through, as a missing observation** (roadmap S21; before it, refused). Nothing is imputed and the row is not dropped: the model's level keeps a state at that period and its likelihood skips it. A node's fit also skips a period where a *parent* it regresses on is undefined. Refused only past half the window, or below the floor of observed periods. See [Fitting through undefined periods](#fitting-through-undefined-periods). |
| **A formula node reading the rate** | Refused over any window containing an undefined period, with `attribution_failed` and the dates: a factor with no value has no decomposition. |
| **A fitted node reading the rate as a parent, in its attribution windows** | Refused the same way (`attribution_failed`, roadmap C29): the contribution is `β × Δparent` over the windows' periods, and a period with no parent value has no product. The *fit* runs through such periods (row above); the reference and analysis windows must not contain one. |
| **`_check_contiguous`** | Unaffected. Contiguity is a property of the *dates*, and an undefined period keeps its row, which is precisely why the value is carried in place rather than dropped. |
| **The block bootstrap** | Nothing new. Replicates that come out non-finite are dropped and the interval is withheld or computed from the survivors, under the existing `ci_status: "nonfinite_bootstrap_replicates"`. Where the rate's own aggregate is decomposed (`aggregation: "components"`), the resampling runs over the window's *defined* periods, so replicates and the exact value agree about which periods exist. |
| **`snap_window` / coverage validation** | Unaffected. Both ask whether the window's periods lie inside the node's data; an undefined period is inside it. |

### Fitting through undefined periods

A rate with a zero denominator in some periods, such as a B2B tree's average
sales cycle in a week where no deal closed, has no value there. Until roadmap
S21 that cost the node its whole posterior: the fit refused. A missing
observation is the case a state-space model is built for, so the fit now runs
through it.

**What the model does.** The local level (and a
[local linear trend](yaml-reference.md#metrics)'s slope) keeps a state at every
period. At an undefined period the likelihood is not evaluated. Under NUTS
the Kalman filter predicts and does not update there, so the level carries
forward and its variance grows by one step's worth per dark period. Under
ADVI and under a declared non-Gaussian `likelihood` the explicit latent's
likelihood is restricted to the observed periods. Those are the same model,
and the test suite checks that the two agree within Monte-Carlo error.
Trend, seasonality, lags and regressors stay on the full calendar. No period
is imputed, and no row is dropped, so nothing is re-dated. The level drawn at
an undefined period is the posterior given the periods on either side of it.
It is wider than at an observed period, and wider the longer the dark run.

**Which periods are unobserved.**

- **The node's own undefined periods.** This is the case the change is for.
- **Periods where a parent it regresses on is undefined**, read at the
  parent's lag. The regression `y[t] = … + β·x[t]` has no value where `x[t]`
  has none, so that period carries no observation of the model, and the
  child's own value there is set aside. The other options were worse.
  Refusing would cost the child its posterior for a gap in someone else's
  series, and filling `x[t]` would invent a regressor value. Setting the
  period aside discards information and invents none.
- **For a formula node**, periods where the residual
  `observed − formula(parents)` is not finite, such as a zero inside the
  formula's own division. These are named `<formula>`.

An *infinite* value is not undefined. It is a value the source computed
wrongly, usually a division without `NULLIF`, and the fit refuses it by name.

**What is still refused.** A fit with fewer than 10 *observed* periods,
because the floor counts observations, not calendar periods. And a fit with
more than **half** its periods unobserved. That cap is not a statistical
bound. On a planted world (120 periods, 12 seeds per share, with undefined
periods placed at random and, separately, concentrated where the level was
low), the coefficient's 95% interval covered the planted value in 10–11 of 12
fits at every share up to 60%, which matches the fully observed baseline of
10 of 12, and it grew wider rather than biased. The cap is where the question
changes. Past half, most of the level is interpolated rather than observed,
and the RCA trend delta reads it. A series undefined in most periods at its
grain is a sparser series than that grain: declare it one grain coarser,
where it is defined.

**What the payload says.** Every fit carries `diagnostics.n_observed` and
`n_periods`. Every `fit_window` (the RCA node, `GET /metrics/{name}`, MCP's
`explain_metric`) carries `n_observed` beside `n_periods`. When any period
was skipped, the fit also carries an `unobserved` block (the count, the
share, `by_series` naming whose gap each was, and the first 20 dates) and an
`unobserved_warnings` sentence. The UI prints "fitted on 84 observed of 110
weeks" wherever it prints the fit window, and the export does too.
`fit_quality` does **not** move. A fit through dark periods is a correct fit
that is honestly less sure where the series is dark, and its intervals
already say so. Read the observed count, not the window length, as the
evidence behind the node's coefficients.

**The posterior predictive check** compares observed periods only, because an
undefined period has no data for the model to reproduce. Its band keeps the
calendar, with `null` (a gap in the chart) at each unobserved period, listed
in `band.unobserved`. Its `resid_acf1` statistic pairs neighbouring
*observed* periods, which can sit either side of a gap. The replicates are
scored the same way, so the check stays a valid comparison, but read it as
"lag-1 among observed periods".

**One mismatch to know about.** A rate node's `baseline` and `actual` are
`Σnum / Σden` over the window's *defined* periods. Its `trend` component is
the mean of the level over *all* of the window's periods, including the
interpolated ones. The level is smooth, so the two rarely differ by much, but
on a window that is mostly dark the trend component describes periods the
baseline does not.

## What data the fit sees

RCA fits each node on data **strictly before the analysis window** (`fit_end =
analysis_start`, an exclusive cutoff; only whole periods that *end* by the
cutoff are used, so a coarse period straddling the anomaly can't train the
model). This matters: if the anomalous window were
included in the training data, the flexible trend could absorb the anomaly as
"drift" and the parent coefficients would be dragged toward a compromise between
the normal regime and the incident. Fitting on the pre-anomaly period only means
the βs encode the *normal-regime* relationship, so `beta_raw × Δparent` answers
the question you actually asked: "given how these metrics normally relate, how
much of this change do the parents explain?" (This mirrors the CausalImpact
methodology of fitting on the pre-period and treating the post-period as a
counterfactual.)

Two consequences worth knowing:

- **Normalization follows the fit window.** z-scoring and prior rescaling use
  only the pre-anomaly rows, so the anomaly no longer inflates the scale used to
  normalize it. Because priors are rescaled with sample statistics
  (`scale = x_std / y_std`), the effective prior in business units is mildly
  data-dependent. That pragmatic, empirical-Bayes-adjacent choice is what
  makes business-unit priors possible.
- **`/analyze` defaults to the full window.** The exploratory `POST /analyze/{name}`
  endpoint fits on all loaded data unless you pass `?fit_end=<date>`. To
  reproduce an RCA node's fit on exactly the data RCA used, pass
  `?fit_end=<analysis_start>` — the sampler defaults to NUTS here, as it does
  on RCA itself.

### The reference window is not the training window

A natural misreading of RCA's four dates is that the model is fitted on the
reference window, and that a longer reference therefore buys a better model.
Neither is true. The fit window is **all loaded history before
`analysis_start`** that the node *and its parents* cover, regardless of the
reference dates; the reference window only defines the **comparison
baseline** the gap is measured against (`gap = mean(analysis) −
mean(reference)`). Widening the reference does nothing for fit quality;
widening `--start-date` does. The fit window is per node: a short series
elsewhere in the tree does not shorten it, and a short parent shortens only
the fits that read that parent (the RCA node payload's `fit_window` and
`GET /metrics/{name}` report the periods actually trained on).

That baseline role is why "as long as possible" is the wrong instinct for the
reference. On a metric with any underlying trend, a very long reference turns
the gap into "current level vs long-run average", and the attribution dutifully
hands most of it to trend. Coherent, and useless for incident analysis. The
model's trend component already measures drift explicitly; the reference should
isolate the *regime the analysis window departed from*.

When you omit both reference dates, RCA supplies the **matched adjacent
block**: the window ending the day before `analysis_start`, sized 4× the
analysis length with a floor of 28 days, rounded to a whole-week length when
any node in the target's ancestor scope declares seasonality (so the weekday
mix stays balanced), extended to hold at least one whole period at the
coarsest grain in scope, and clamped to the loaded data. Adjacent, so no trend
accumulates between the windows; a few multiples long, so the baseline mean is
stable without reaching into a different regime. The response echoes the
resolved window and sets `reference_defaulted: true`. Override it when you
have a deliberate baseline in mind, and if you pick a non-adjacent one on a
growing metric, expect trend to absorb part of the gap.

Whichever block is used, it is one choice among neighbours, and the credible
intervals never see that choice: the bootstrap resamples periods *inside* the
two windows, so `ci_95` is silent about what a different reference would have
said. The response therefore carries `reference_sensitivity` (roadmap S23): the
same attribution re-run, over the same fits and without fitting anything,
under a block one period earlier and one whole block earlier (whole periods
of the scope's coarsest grain, so a monthly tree moves by calendar months),
with a verdict — `stable` when the top-ranked
cause and the gap's direction survive both, `unstable` when either changes
(the alternatives say which, and what it became), `unavailable` when no
neighbouring block fits inside the loaded history. Read `unstable` as "the
answer depends on which weeks you call normal", which is a property of the
data around the incident, not a fault in the engine; read `unavailable` as
unchecked, never as fine. When the published run ranked no cause at all — a
source metric, a gap too small to attribute — there is no top cause to
survive anything: `top_cause_stable` is null, `compared` is `["gap_sign"]`,
and a `stable` then speaks for the gap's direction alone. The `gap_range` beside it is a sensitivity band
across the blocks tried, not an interval — it is deliberately kept out of
`ci_95`, because window choice is not sampling error and widening the interval
would misstate both.

## Declared signs and scale confounding

`expected_signs` on a probabilistic node declares the direction you believe an
effect runs. It is deliberately **not** a prior: the fit stays unconstrained,
and when the `beta_raw` posterior puts less than 10% of its mass on the
declared side, the fit carries a `sign_warnings` diagnostic instead of quietly
shipping a coefficient that means something else.

Take a contradicted sign seriously as a *modeling* signal, not a fitting
error. The most common cause is **scale confounding** in a level-on-level
edge: a dollar flow regressed on a user count, where both series grow with
the business. The dominant covariance is "bigger base → more of both," and
the learned coefficient answers that question, not the per-user propensity
question the author meant. What-if simulations then move the child in the
"wrong" direction with full statistical justification. The cure is to make
both sides scale-free (regress the churn *rate* on the active *share*, at a
grain where those ratios are stable) or to control for the base explicitly.
Clamping the sign with a constrained prior just forces the model to fight
data that genuinely contradicts the edge as defined.

## Parents that move together

Two parents that ride the same underlying thing — an activation rate and an
engagement intensity, say — leave the fit with a well-determined **sum** and a
poorly-determined **split**. The likelihood is nearly flat along "more of A,
less of B", so the data pins their combined effect and says much less about
which of them gets the credit. RCA reports exactly that split, per parent.

The posterior is honest about this on its own: each parent gets a wide
interval, and their total a narrow one. What the posterior cannot say is that
the two widths are *one* ridge measured twice. So every fit with two or more
parents is checked against the design matrix it was handed and reports:

| `collinearity_status` | What it means |
|---|---|
| `ok` | Checked, and the parents are separable. `collinearity.max_abs_correlation` is the number behind it. |
| `moderate` | Some pair reaches \|r\| ≥ 0.7, or some parent VIF ≥ 5. Their total is the sound number; the split between them is the soft one. |
| `high` | Some pair reaches \|r\| ≥ 0.9, or some parent VIF ≥ 10. The split is not a measured quantity — do not read either parent alone. |
| `unavailable` | The check could not run. An unchecked design, not a clean one. |
| *absent* | Nothing to check: a formula node, one parent, or no fit. |

`collinearity.pairs` names the parents with their correlation;
`collinearity.vif` names parents that are largely explained by their siblings
*jointly*, which no single pair shows (three parents where the third is the sum
of the first two have modest pairwise correlations and a degenerate design).
VIF is only computed with three or more parents — with two it is identically
1/(1 − r²) and would restate the pairwise number. `collinearity_warnings`
carries the same finding as prose, on the node, in the RCA table and export,
over MCP and in the UI, next to `sign_warnings`.

This is a description of the regressors, not an inference: no hypothesis is
tested and no p-value is produced. Nor does it move `fit_quality` — a collinear
fit is not a broken fit, it is a correct one that is properly unsure about the
split. What it changes is what you may do with the output: **read a flagged
pair as one cause with one combined contribution, and do not rank its members
against each other**, however different their `share_of_gap` look. The durable
fix is in the tree rather than the fit — merge the two metrics, drop one, or
redefine one so it is not a restatement of the other.

## A parent that does not move

A parent whose series holds one value across the whole fit window — an
expected-share curve that is legitimately zero until the season starts, a
feature that has not launched, a stock held flat — is **left out of the fit**
rather than failing it. A constant column is a multiple of the intercept's,
so its coefficient is not identified: the likelihood is flat along it, and the
posterior would be the prior restated. And it carries no information about
how the metric moved, because it did not move. Dropping it therefore cannot
change the posterior on the parents that were fitted; the only thing lost is
a claim the data could not have supported.

"Does not move" is judged relative to the series' own level, not as an exact
zero: a series counts as constant when its whole range over the fit window
(largest value minus smallest) is within one part in a billion of its largest
magnitude. The exact test is the wrong one, because most decimals have no
exact binary form: a price held at 4.99 has a computed standard deviation of
about 1e-15 rather than 0, and standardizing by that turns rounding noise
into a regressor. The relative test treats 4.99, 0.1 and 5.0 alike, and it
leaves a small-valued series that really varies alone: a rate moving between
0.0010 and 0.0012 has a relative range of 17%. The same test decides whether
the node's own series has "no variance" (the `fit_failed` case above), and,
for a formula node, whether there is any residual to model: an identity that
holds to rounding has none, and its residual is measured against the metric's
level rather than its own.

The drop is never silent. The fit logs a warning naming the node, the parent
and the window; the node carries `dropped_parents: [{parent, reason}]` on
every surface — `GET /metrics/{name}` and `POST /analyze/{name}` (beside
`fitted_parents`, the list the posterior summary's `beta_raw[i]` rows follow),
every RCA node, `explain_metric` and `run_rca` over MCP — and the UI keeps a
labelled row for it in the coefficient and contributions tables. Read the
node's per-parent numbers as **the attribution excluding that parent**, not
as a table in which the parent scored zero. If the parent moved between the
reference and analysis windows (the season started inside the analysis
window), that movement is real and no coefficient can carry it, so it lands
in `unexplained` — which is the honest place for it.

Two boundaries. A node whose parents are *all* constant is still
`fit_failed`, with a reason that says so: a regression with no varying
regressor has nothing to learn, and fitting it as a root would be a different
model from the one the tree declares. And "constant" is judged on the column
the model sees — lag-shifted, and cut at `fit_end` — so a parent that comes
alive only inside the analysis window is constant for RCA's purposes even
though the loaded series is not. What-if refuses a scenario that routes a
change through a dropped parent's edge (there is no coefficient to carry it),
and is unaffected by one the scenario never touches.

This is a different thing from a parent that is constant *within a window*
but varied over the fit, which is the bootstrap degeneracy under
`ci_status: "degenerate_bootstrap_spread"` below: there the coefficient
exists and the interval on its contribution is withheld; here there is no
coefficient at all.

## The observation model: noise that grows with the level

One noise level for a whole history is the wrong model for a count or a
currency flow on a business that has grown. A metric that averaged 5 a week
two years ago and averages 40 now scatters by about 2 then and about 6 now.
A single standard deviation fitted to both lands between them: the intervals
are too wide for the early periods and too narrow for the recent ones. An
analysis window is almost always recent, so the practical effect is
over-confidence about the present. The fit still converges, and the
posterior predictive check often catches it on `min` or `resid_max`.

A metric can declare a different noise model with
[`likelihood`](yaml-reference.md#likelihood):

- **`negative_binomial`** for whole-number counts. The variance is
  `mean + (overdispersion x mean)^2`, where `nb_overdispersion` is the one
  noise parameter the fit learns: 0 is a Poisson, 0.3 means the count's
  standard deviation exceeds a Poisson's by 30% of its mean when the mean is
  large. It cannot generate a negative count, and zeros are ordinary values.
- **`mean_scaled_gaussian`** for a non-negative quantity in any unit. The
  noise is Gaussian with variance proportional to the mean; `sigma_obs` is
  its standard deviation at the series' average level. Use it for currency
  made of discrete events (upgrades, refunds) and for counts that are less
  dispersed than a Poisson, which a negative binomial cannot represent. A
  count that is a share of its parent is the usual case: trials out of
  signups scatter binomially, below the Poisson floor.

**Both keep the mean additive** (an identity link, not a log link). The
fitted mean is still `α + trend + seasonal + Σ βᵢ·xᵢ`, in the metric's own
units, so `beta_raw` is still "units of this metric per unit of the parent"
and RCA's `beta_raw × Δparent` attribution, the trend and seasonal
components and what-if propagation need no reinterpretation. A log link
would have made each of them multiplicative.

**What it costs.** The exact shortcut that integrates the trend out of a
Gaussian fit needs constant Gaussian noise, so a node that declares a
likelihood samples one trend state per period instead. The fit says so
(`level: "explicit_latent"` beside `likelihood` in its diagnostics) and is
slower, most of all on a long daily series. A node that also declares
`trend: {kind: local_linear}` samples its slope the same way, one state per
period beside the level's; it is the same trend with a slope, not a fallback
to a level, and that one fit runs with smaller sampler steps
(`target_accept` 0.97) because two stacked walks diverge at the usual 0.9.

**What it does not do.** The mean is kept above zero by a soft floor at 2%
of the series' average, which matters only when the level sits at zero for
a long run. There is no zero-inflated variant, so a count with more zeros
than its level explains will show it on the `min` check. A
`mean_scaled_gaussian` node is still Gaussian and can put a little
probability below zero where its level is near zero. It is refused outright
on a series that is exactly zero in half or more of its fitted periods: a
variance that shrinks with the mean makes zero periods most likely under a
level of zero, the level follows them down, and on the demo's
`contraction_mrr` the result in those windows was measurably worse than the
default. Such a series stays on the default, with its `likelihood_warnings`. Noise that grows in
proportion to the level itself, typical of spend, is not offered.

## Can the model generate its own data?

Convergence diagnostics answer a narrower question than they look like they
answer. R̂, the divergence count and effective sample size say the sampler
explored the posterior; PSIS k̂ says a variational approximation landed close to
it. None of them asks whether the **model is right for the metric** — and a
badly misspecified node passes all of them in silence, as long as it converges.

So every fit is now checked against itself. Series are simulated from the
fitted posterior and compared with the series the model was actually fitted on,
across four summaries. Each comparison produces a posterior predictive p-value:
the probability, under this model, of generating data at least as extreme as
what was observed. It is reported two-sided, because both tails are findings —
a spread the model never reaches and one it always overshoots are both
misspecification.

| `ppc_status` | What it means |
|---|---|
| `ok` | Checked, and the model reproduces its own data on every statistic. |
| `moderate` | Some statistic has a two-sided p < 0.10. A caveat on a usable fit, not a verdict against it. |
| `severe` | Some statistic has a two-sided p < 0.02. The model cannot generate the data it was fitted on. Also sets `fit_quality: "suspect"`. |
| `unavailable` | The check could not run. An unchecked model, not a validated one. |
| *absent* | Nothing to check: a formula node, or no fit. |

The four statistics are `min` and `max` (the extremes of the series),
`resid_max` (the largest single residual) and `resid_acf1` (lag-1
autocorrelation of the residuals). Each fails for a different reason, and
`ppc_warnings` says which and what it threatens: a `min` failure is usually a
Gaussian likelihood on a quantity that cannot go below a floor — a count, a
rate, anything non-negative — which puts posterior mass on impossible values
and mis-states intervals everywhere, not only near the floor. A `resid_acf1`
failure means structure the mean function should carry is being left in the
noise term, which understates uncertainty on every coefficient because the fit
is treating correlated periods as independent evidence.

One statistic is deliberately **absent**, and it is the one most people would
add first: the standard deviation of the series. The fit normalizes `y` and
`sigma_obs` is free, so a replicated standard deviation matches the observed
one by construction. Measured across a well-specified series, a heavy-tailed
one and a count series it returned p = 0.479 / 0.499 / 0.521 — a statistic that
cannot fail is worse than no statistic, because a reader scores it as a check
that passed.

`ppc.statistics` carries **every** statistic with its p-value, not only the
failing ones, so an `ok` is a measurement rather than an assertion. On a node
that declares `interventions`, `ppc.conditioned_on_interventions` names the
steps the mean function contained when the replicates were drawn: the check
asks whether the model reproduces the series *given* those claims, and a pass
says nothing about the steps themselves (see
[Declared interventions](#declared-interventions-a-step-the-author-dates-and-the-model-sizes)).

Unlike the collinearity check above, a `severe` verdict does move
`fit_quality` to `"suspect"` — and on a NUTS fit it is the only thing that can
have, so `suspect` there means *the model is wrong for this data*, not *the
sampler struggled*. The two want opposite responses: no re-run fixes the first.
What it changes is what you may do with the output: **read the direction rather
than the magnitude**, and treat the node's definition or its likelihood as the
thing to fix. A `moderate` verdict deliberately leaves the gate alone — four
statistics per node cross that band often enough on honest fits that wiring it
to `fit_quality` would make `suspect` the common verdict and drain it of
meaning.

### Looking at it

A p-value says a statistic failed; it does not say **where**. The Metric tab
carries a **Posterior predictive check** panel under the posterior: the series
the node was actually fitted on, drawn over the 50% and 95% quantile bands of
the series simulated from its posterior, with the median replicate and the
periods that fall outside the 95% band marked. `GET /metrics/{name}/ppc`
returns the same arrays if you would rather plot them yourself.

Read the geometry, not the colour — nothing in the chart is tinted by the
verdict, deliberately. On the demo tree's `trials_started`, a count that never
goes below 6, the lower edge of the 95% band runs down to −2.4 and crosses the
zero line: that is the `min` failure, and it is the same fact the warning
states in words. On a node the check passes, the band contains the line and
the reader can see that it does.

Four things the panel is careful about, and each is a way it could mislead:

- **It is the *fitted* window, not the loaded one.** A model fitted for an RCA
  stops before the analysis window on purpose, so its band ends there; the
  caption states the range. Do not read the chart as covering the period the
  RCA is about.
- **On a formula node the line is the residual**, `observed − formula(parents)`,
  because that is what the model fits — not the metric, whose own history is
  the chart above. The caption says so. On an exact identity that residual is
  numerical dust, and the axis will say `4×10⁻¹³` rather than pretend
  otherwise.
- **The count of periods outside the band is a description, not a verdict.**
  It carries no threshold and no status. Across the four demo nodes it reads
  5.6 / 4.6 / 4.5 / 3.6% while their verdicts run `severe` / `moderate` / `ok`
  / `moderate`: it does not separate them. The p-values are the verdict.
- **A tight band is not a good model.** The local-level trend carries one
  latent per period, so it tracks; a band that hugs the line means the trend
  absorbed the movement, which is the in-sample limitation below (limitation
  10) seen rather than described.

When a node has no fit, or the check could not run, the panel says which —
in words, with the reason. It never draws an empty chart, because an empty
chart reads as a clean one.

## Reading coefficients: `beta` vs `beta_raw`

The posterior contains both. `beta` is in z-scored units ("a 1-sd move in the
parent moves the child this many sds") and is what the sampler actually works
with. **`beta_raw` is the one to report**: it is the same coefficient in
business units, d(child) per unit change of the parent. Priors in the YAML
are stated in business units and translated internally, so `mu: 0.1` on
`sessions → orders` really means "one extra session is worth ~0.1 orders".

## How RCA attributes a change

Given a reference window and an analysis window, each metric's change is its
**window-mean difference**: `gap = mean(analysis) − mean(reference)`.

- **Formula nodes** get exact **symmetric per-day** Shapley attribution. Both
  windows are evaluated day by day, and each parent's contribution is the sum
  of three exact Shapley games: a **window-means bridge** (reference means →
  analysis means), plus the parent's share of the **within-analysis-window
  co-movement term**, minus its share of the **within-reference-window**
  counterpart. The parts telescope, so contributions sum exactly to
  `mean over analysis days of formula(parents that day) − mean over reference
  days of formula(parents that day)`. This holds for the numbers RCA publishes,
  not only for `GET /shapley`: each contribution's `estimate` **is** the exact
  Shapley value, and the bootstrap supplies only its interval. Together with
  `unexplained` (below, computed from the same exact decomposition), the
  contributions reconcile with the node's own gap to machine precision.
  Compared to Shapley on window means,
  this attributes *shifts* in the parents' within-window covariance to the
  parents, while a covariance that is merely *present* but unchanged in both
  windows contributes nothing. For `revenue = orders × aov`, "the big orders
  disappeared" is exactly an orders–aov covariance shift, and it shows up in
  the attribution instead of in `unexplained`. (For non-product
  formulas the co-movement terms are each window's full Jensen gap
  `mean f(daily) − f(means)`.)
- **Probabilistic nodes** get posterior attribution: contribution of parent i
  is the distribution `beta_raw[i] × (parent's gap)`. For lagged parents, the
  parent's gap is measured over windows shifted back by the lag, the parent
  values that actually influenced the analysis window. Every lagged
  contribution (both attribution methods) reports which windows those were:
  `lag` and `parent_windows` `{reference, analysis}`, the node's snapped
  windows shifted back by the lag. Narrate a lagged parent with *its* dates,
  and reuse them as the windows for any follow-up analysis of that parent
  (drill-down RCA, slicing). Unlagged contributions omit both keys.
- **Probabilistic nodes also report a `components` block**: the fitted model's
  own trend and seasonal terms, as window-over-window deltas with credible
  intervals (see below).

**Reading the two views (formula nodes).** The three games surface as two
presentations. The **headline** is the window-aggregate bridge: each parent's
means-bridge contribution plus one explicit *co-movement shift* row (the
summed interaction term across parents, `interaction` in the response). This
is the standard price/volume/mix decomposition, with the interaction shown as
its own labeled line rather than silently split among the factors. A large
co-movement row ("price and volume started moving together differently") is a
finding, not a nuisance. The **detailed** view splits each parent into
`means + comovement = total` (the `decomposition` on each contribution). For
a product the co-movement term is exactly the parents' covariance delta,
split evenly; for ratios and other formulas it is each window's full
within-window Jensen term, so read it as "co-movement", not strictly
"covariance".

**Closed form for a 2-parent product.** The three games above are general
and hold for any formula, evaluated per day. For the common case of a formula
`A × B` with exactly two parents, they collapse to a closed form worth having
memorized:

```
φ(A) = Δmean(A) × (mean_ref(B) + mean_an(B)) / 2  +  (cov_an(A,B) − cov_ref(A,B)) / 2
φ(B) = Δmean(B) × (mean_ref(A) + mean_an(A)) / 2  +  (cov_an(A,B) − cov_ref(A,B)) / 2
```

Each parent's share is its own mean shift, valued at the *average* of the
other parent's reference- and analysis-window means (the means-bridge term),
plus half of however much the two parents' within-window covariance shifted
between the two windows (the co-movement term, split evenly since a product is
symmetric in its two factors). The two `φ`s sum exactly to
`mean(A×B over analysis) − mean(A×B over reference)`, with no remainder. That
is also why a real behavioral change like "the large orders disappeared"
(an orders–AOV covariance shift) shows up in the attribution instead of
draining into `unexplained`.

Every contribution is summarized as an `estimate` (mean), a 95% interval
(`ci_95`), and `prob_same_direction` (the probability mass on the dominant side
of zero). These intervals reflect **two** sources of uncertainty:

1. **Coefficient uncertainty** (probabilistic nodes): the `beta_raw` posterior.
2. **Window-sampling uncertainty** (all nodes): a window mean over a handful of
   periods is itself a noisy estimate (its sd shrinks only like 1/√periods,
   brutal for a 2–3 day "what happened this weekend?" window). RCA resamples
   each window's rows with a **circular moving-block bootstrap** (block length
   per grain: up to 7 days, 4 weeks, or 2 months, resampled jointly across the
   node's parents so cross-metric correlation within the window is preserved)
   and composes the resampled window-mean differences with the coefficient
   posterior. Formula-node contributions get their CIs entirely from this
   bootstrap; the *relationship* is exact, but the window means feeding it
   are not.

The bootstrap assumes the series is roughly stationary within each window with
serial dependence of at most about a block. Replicates are seeded per RCA
call, so identical requests return identical numbers. A window that snaps to
a **single period** degenerates the bootstrap to identical replicates, so the
CI is withheld instead of reported as zero-width: formula nodes get
`ci_status: "degenerate_single_period"` with `ci_95: null` on their
contributions; posterior nodes keep their coefficient-posterior CI but are
flagged `"posterior_only_single_period"` because the window-sampling
component is absent. A third value, `"nonfinite_bootstrap_replicates"`, means
enough replicates evaluated to a non-finite number that the interval was
computed from the survivors or withheld entirely; the cause is again a
near-zero denominator, this time hit only by some resamples. Treat it the same way: the
point estimate is exact, the interval around it is not something the engine is
willing to claim.

A **parent constant within a window**, such as an unlaunched feature, a stock
held flat, or a seasonal business's off-season, makes every replicate resample
the same number, so the interval would come out exactly zero-width. That is not
certainty, it is the absence of information, and it is withheld: `ci_95: null`
and `prob_same_direction: null` with `ci_status: "degenerate_bootstrap_spread"`.
(A parent constant over the whole *fit* window has no coefficient to begin
with and is [dropped from the fit](#a-parent-that-does-not-move) instead.)
The slice panel holds the same posture: a slice constant within each window
collapses its excess replicates, so its `ci_95`, `prob_concentrated` and
`noise_level` are withheld under the same `ci_status`, and the `localized`
verdict is withheld with them — a claim whose evidence was declined is not
made. (Until roadmap C30/C34 the slice path published the zero-width interval,
`prob_concentrated: 1.0`, and the verdict; the tree's guards stopped one
module short of it.)
More generally, **no published `ci_95` is ever zero-width**; if you see one,
it is a bug.

**And no published direction probability is ever exactly 1.** It is a
proportion over 500 bootstrap replicates, so the only values it can take are
`k/500`. There is nothing between **0.998** and 1, and a count that saturates,
every replicate on one side, is the estimator running out of resolution, not
a measurement of certainty. Saturation is most likely exactly where the
evidence is thinnest, so it is published as the ceiling with a companion
`prob_same_direction_censored: true`, and every surface renders it as the
bound it is: **`>99.8%`**, never `100.0%`. Read that as "no replicate crossed
zero", which is a real and useful statement, and not as "the sign is certain",
which is not one this estimator can make. The same rule and the same flag
apply to `prob_concentrated` on slices and to `prob_direction` in what-if,
where the ceiling is set by the Monte Carlo's draw count instead. The one
exception is a what-if delta with *no spread at all*, an exact propagation
through an identity from a pinned intervention, which really is known and
keeps `1.0`.

> **Short windows are still short.** The block cap that used to halve the
> resampled variance is fixed, but two limits remain and both live in
> [S6](../knowledge/roadmap.md#statistical-rigor-s--a-standing-workstream),
> which will estimate block length from the data rather than taking it from a
> per-grain constant:
>
> - Under serial dependence, a short window simply carries little information
>   about the series' long-run variance, measured at 0.17–0.61 of the true
>   sampling variance across every block length tried, on an AR(1) at ρ=0.6.
>   That is inherent to the window, not a defect in the estimator.
> - The daily block constant of 7 **resonates with a weekly cycle**: a 7-day
>   block contains each weekday exactly once, so a weekly seasonal component
>   cancels identically in every replicate and the interval comes out narrower
>   than at neighbouring block lengths. Measured on the bundled demo tree, the
>   published interval width at block 7 is roughly a third of its width at
>   block 3. Read a daily-grain interval on a weekday-seasonal metric as
>   optimistic until S6 lands.

### `components`: trend and seasonal, made explicit

For a fitted (probabilistic) node the model already decomposed the series into
trend, seasonality, and regression, so RCA reports the first two instead of
lumping them into `unexplained`:

- **`seasonal`** is the window-over-window change in the fitted Fourier
  component. It is parametric in time, so it evaluates in both windows exactly.
  This is where **window composition bias** becomes visible: a reference window
  with 1.4 weekends compared against an analysis window with 2 creates a real
  seasonal gap that is *not* anyone's fault. Prefer whole-week windows (7, 14,
  28 days) to avoid manufacturing it.
- **`trend`** is the fitted level's forecast change: the analysis window lies
  after the fit period (RCA fits strictly before it), and a random-walk local
  level forecasts flat at its last fitted state, so the analysis-window trend
  is `trend[last fitted day]`, compared against the reference-window mean of
  the fitted trend. A metric declared `trend: {kind: local_linear}` forecasts
  along its last fitted slope instead — `trend[last] + k · slope[last]`, `k`
  periods past the fit — and the interval then carries the slope's posterior
  uncertainty as well as the last level's.

  Its CI comes from the posterior of that last state, not from forward
  simulation of new steps. **That is an understatement, not a design note**
  (open, roadmap S16): a random walk accumulates variance with every step past
  the fit end, so the honest interval should widen the further the analysis
  window sits from the fit, and this one does not. A one-day analysis window
  and a ninety-day one starting the same date report the identical trend
  estimate *and* the identical interval. The flat *point* forecast is correct
  for a local level (roadmap S8 / 3.4 address nodes with genuine momentum); the
  flat *interval width* is not. `components.trend` is usually the number that
  gets narrated, so treat it as the least conservative figure in the response.

Formula nodes and roots have `components: null`. An accumulating stock has one
component of its own, `momentum`: what it would have done with every flow held
at its reference value (see [Accumulating stocks](#accumulating-stocks)).

### `unexplained`

Contributions generally do **not** sum to the node's observed gap; the
remainder is reported as `unexplained`.

- For **probabilistic** nodes,
  `unexplained = gap − Σ parent contributions − trend − seasonal − Σ interventions`
  (the last term only on a node that declares `interventions`). With the
  model's own components broken out, what remains is observation noise and
  genuine model misfit: an unmeasured driver, a wrong lag, a nonlinearity.
- For **formula** nodes it is only the target's own measurement noise around
  the identity: both windows are reconstructed per-day from the parents, so an
  exact identity has `unexplained = 0` up to floating point, and anything
  nonzero means the target's own series genuinely disagrees with
  `formula(parents)` inside one of the windows.
- A **derived** node is a formula node with no `source` of its own, whose
  series *is* `formula(parents)`. Its `unexplained` is `0` **by construction**,
  and the response says so with `unexplained_status: "definitional"`. That zero
  is not a reconciliation: nothing was compared, because there is no
  independently measured series to compare against. Read it as *we did not
  check*, and if you want the check, give the node a `source`. (breakdown then
  verifies the identity against the fetched series at **load**, over the whole
  window, and warns with the worst periods, so drift is reported even where no
  RCA looks.)

- For an **accumulating stock** it is the measured gap minus the gap of the
  replayed identity: what the stock did outside its declared flows. It is
  `"definitional"` when the stock's exit rate is implied from the stock itself,
  because then the identity closes by construction and any such change is
  inside the exit rate ([Accumulating stocks](#the-derived-exit-rate)).

`unexplained_status` is `"measured"` everywhere else, including on every
probabilistic node. The distinction exists because a zero that was measured and
a zero that was assumed look identical on a screen, and reading the second as
the first reports a verified identity nobody verified.

A large `unexplained` is a finding, not an error. It says "neither the parents
you modeled nor the fitted trend/seasonality account for this move."

### `share_of_gap` can exceed 100%

Shares are `contribution / gap` and are not clamped. Two parents can push in
opposite directions (one +145%, one −45%), which is exactly what happened and
worth seeing. The UI clamps only the *edge width*, never the numbers.

### `ranked_causes` is a heuristic

The ranking propagates a score from the target upward. Each hop weights a
parent by `min(|share|, 1)` divided by the **total** gross share its siblings
had to move, so a node whose parents largely cancel passes on less influence
than one whose parents agree, and a parent explaining 165% of a gap scores
*below* one explaining a clean 80%. A share far past 100% means the
decomposition needed a lot of offsetting movement to land on a small net gap,
which makes the split *less* well-identified, not more. Because a node's
parents' weights sum to at most 1, a hop can never inflate influence.

It remains a triage ordering, "look here first", not a probability. For
rigor, read the per-node contributions and their credible intervals.

One node kind is scored differently. A node's score includes everything its
parents explain, so an ancestor can never outscore its child, and an
accumulating stock would always rank above the exit rate or inflow that moved
it. Such a stock is ranked on what its paths leave to it, the momentum and the
residual ([Accumulating stocks](#how-rca-decomposes-an-accumulating-stock)).

Only paths that actually carry influence appear: a node no hop ever reached is
absent from `ranked_causes` entirely (`via` is never `null`), while a node that
*was* reached and explains nothing stays, scored 0.0, with the child it was
reached through. The full inventory of what was in scope, including nodes that
could not be analyzed at all, is `nodes`, not this ranking.

### Multiplicity: a ranking is a search

One RCA on a mid-sized tree produces on the order of thirty intervals and
`prob_same_direction` values, and then sorts them. Two consequences worth
holding onto:

- **The winner's interval was computed before it was selected.** A
  pre-specified node's `ci_95` means what this document says it means. The
  interval on the *top of a ranking* does not carry the same guarantee. The
  maximum of many noisy quantities is biased upward, and some intervals will
  exclude zero even when nothing is happening.
- **Re-running with different windows is a search.** The window pair is a free
  choice with no cost to retrying, so trying several and reporting the one that
  produced the clearest story is the same failure mode this engine exists to
  avoid. Pick the window from the incident, not from the result.

The engine does not currently correct for this (roadmap S15). The practical
defence is to state your target node and windows before you look.

## Accumulating stocks

A stock (open deals, inventory, active subscribers, customers to date) is a
level carried from one period to the next. It does not respond to its flows the
way a regression child responds to a parent; it *integrates* them. Fitting
`open_deals` as a regression on `leads` asks a level-on-level edge to describe
an integral, and it cannot: the stock keeps moving after the flows settle, the
regression's trend absorbs the carry-over, and the stock's own innovation comes
out large whenever its flows moved. Every canonical fake_companies tree worked
around this, in writing, before breakdown could say it.

`accumulates:` ([YAML reference](yaml-reference.md#accumulation-stocks-that-change-only-through-their-flows))
declares the bookkeeping identity instead. Nothing is learned to state it: the
engine checks it against the data at load, replays it exactly in RCA, and solves
it for a steady state in what-if.

### The two forms

**Form F (flows)**: `S[t] = S[t-1] + Σ inflows[t] − Σ outflows[t]`. Linear, and
every path enters the stock one for one. Each inflow and each outflow is a
separate answer in the decomposition.

**Form R (rate)**: `S[t] = S[t-1] · (1 − h[t]) + Σ inflows[t]`. What leaves is a
share `h` of what is there, so the exit rate is a parameter of the stock rather
than a flow beside it. The engine derives `h` and adds it to the tree as its own
node. In Form R the exit rate is the one specific root for anything that changes
how long items stay: a stall, a capacity cut, slower turnover.

The accounting is exact in both. What Form R adds is a parameterization: it says
outflows scale with the stock. That is a modeling choice, a one-compartment
model of what may really be a multi-stage pipeline. It is still an identity on
observed series, because `h[t]` is *defined* as `outflow[t] / S[t-1]` and the
engine checks it.

### Which form to use

| Situation | Declare | Why |
|---|---|---|
| Outflows are measured, and the separate flows are the answers you want (new against churned subscriptions, shipments against sell-through) | **Form F** | Each flow is its own row. A planted drop in shipments reads as "shipments", not as a change in a rate. |
| The mechanism is a duration or a hazard (deals sitting longer, inventory turning slower, a churn rate that moved), and you want one specific root | **Form R** | The exit rate *is* the mechanism. A stall is a fall in `h`, which Form R names in one row; Form F spreads it over every outflow that fell. |
| Form R, and the outflows are measured | **Form R with `outflows`** | The exit rate is derived from them, so the identity keeps a residual the load check and RCA can measure. Prefer it to the implied form whenever you have the outflows. |
| Form R, outflows not measured | **Form R, implied** | The exit rate is whatever closes the identity. Convenient, and the stock then has no residual of its own (see below). |
| The stock is not a period-end level: an average over the period, or a count of everything active *during* it | **Neither** | The identity is about the level at the end of each period. See [When to declare neither](#when-to-declare-neither). |
| Nothing flows out, ever (customers acquired to date) | **Form F, inflows only** | A pure accumulation. Valid for RCA; what-if refuses it, because it has no steady state. |

Two consequences of the choice are worth knowing before an incident, not
during one:

- **Form F credits an outflow that only reacted.** When arrivals surge, the
  stock grows, and a week later more items leave simply because more are there.
  Form F credits that reaction to the outflow path, with the opposite sign: on
  a seeded pipeline with arrivals up 40%, the inflow path is +69 against a gap
  of +26 and the outflow path is −40. Form R reads the same world as the inflow
  alone (+41 of +26, the exit rate −14.5), because the exits that scale with
  the stock are inside `h · S[t-1]`.
- **Form R's exit rate is a mixture.** See the caveats below: an aggregate exit
  rate moves when the stock's composition moves, even if no item's hazard did.
  In that same surge the exit rate *rose* (fresh arrivals include more of the
  fast-leaving kind), which is why it took −14.5 rather than zero.

**The four canonical fake_companies trees, as worked examples** (read-only
references; the trees themselves are rebuilt in fake_companies, not here):

- **Meridian, `open_deals` → Form R** with `inflows: [leads]`,
  `exit_rate: deal_exit_rate`, `outflows: [closed_deals]`. The planted
  `legal_backlog` scenario slows every pipeline stage; the question is "are
  deals leaving more slowly", which is the exit rate. `closed_deals` is already
  in the tree (`deals_won + deals_lost`) and the identity closes exactly at day
  and week grain in every clean world, so the exit rate is derived from it and
  the residual stays a measured data-quality signal: it breaks only under the
  two planted data faults.
- **Bristlecone, `trade_inventory_build` → Form F** with inflows of units
  shipped and outflows of `pos_units`. The answers wanted are the two flows
  (did the retailer over-order, or did sell-through drop), and both are
  measured. Shipments are in cases and the stock in units, so the tree needs a
  formula node converting `shipped_cases` to units, named as the inflow; the
  load-time drift check is what catches the units if it is missed.
- **Alpenglow, `customer_base` → Form F, inflows only.** Customers acquired to
  date is a running total of new customers with nothing flowing out: a pure
  accumulation. RCA can then say which inflow moved it, and how much of its gap
  is momentum (a growing base has a gap with nothing having changed). What-if
  refuses it by name.
- **White Cube, `active_subscriptions` → neither, until it is a period-end
  count.** It is "distinct subscriptions active during the week", a
  `count_distinct` over daily rows, so a subscription that started and churned
  inside one week is in the stock and in both flows. With a period-end count it
  would be **Form R** (churn is a hazard, and `customer_churn_rate` is the story
  B root) with `outflows: [churned_subscriptions]`. Declared on the current
  count anyway, the load check names the mismatch and the turnover lands in the
  residual. Note also that today's `churned_subscriptions` is a formula *child*
  of `active_subscriptions`; Form F with it as an outflow would be a cycle,
  which is one more reason Form R fits this stock.

### When to declare neither

The identity holds for a **period-end level**: the stock at the close of each
period. Three common metrics are stocks in breakdown's `kind` sense (they take
the last value when resampled) and are not period-end levels:

- an average level over the period (mean daily inventory for the week);
- a count of entities active at any point in the period (`count_distinct` over
  daily rows), which is at least the period-end level and differs from it by
  the period's turnover;
- a stock reported at a different moment than its flows are cut (a Monday
  snapshot against Sunday-closing flows).

Declaring `accumulates` on any of them makes the identity miss by the
difference every period. The load check warns (and names a `count_distinct`
fold specifically); in Form F and Form R with outflows RCA reports it as
`unexplained`; in implied Form R it would silently become part of the exit
rate. If you can, bind the period-end snapshot instead. If you cannot, leave
the stock as a regression or a source.

### The derived exit rate

The engine derives `h[t]` at load, at the stock's grain:

- with `outflows`: `h[t] = Σ outflows[t] / S[t-1]`;
- implied: `h[t] = (S[t-1] + Σ inflows[t] − S[t]) / S[t-1]`.

It is a `kind: rate` node whose denominator is the stock **one period back**, so
its window value is `Σ outflow / Σ S[t-1]`, the share of the stock open at the
start of each period that left during it. It is undefined in a period that
opened empty and in the first loaded period (no `S[t-1]`); neither is filled,
roadmap S21's fit runs through such a period, and a window aggregate drops it.
It has no parents: Form R declares it exogenous, which is the claim that makes
it a candidate root.

**What implied costs.** An implied exit rate closes the identity by
construction, so the stock has no residual: its `unexplained` is `0` with
`unexplained_status: "definitional"`, and the UI says "none by definition
(implied exit rate)". Anything that moved the stock outside its declared inflows
is then *inside* the exit rate: a write-off of 200 deals reads as a one-week
spike in deals leaving, a CRM sync gap reads as deals leaving or arriving, a
missing inflow reads as a negative exit rate. The load check counts the periods
where the implied rate is outside `[0, 1]` and names the worst, which catches
the large faults and not the small ones. Declare `outflows` whenever you measure
them; the exit rate is then derived from them and a write-off stays a measured
residual (on the seeded world, exactly −40 for 40 deals written off in the
analysis window's first week).

**Three caveats that belong next to any exit rate or steady state:**

- **Little's law holds exactly only at equilibrium or over long intervals.**
  `S* = Σ inflow / h` is where the stock is heading at these rates (Little,
  1961). Over a finite window it holds exactly only when the window starts and
  ends in the same state (Little, 2011). Mid-stall, `S / outflow` is a turnover
  time, not the duration any real item will have.
- **An aggregate exit rate is a mixture.** A one-compartment rate moves when the
  stock's composition moves. In the design's two-class pipeline, after a stall
  ends and both classes' exit probabilities are back at baseline, the aggregate
  rate stays 4% to 8% low for weeks, because the stock now holds more slow
  items. Per-stage stocks, each with its own identity, separate the two; slicing
  the exit rate by stage answers the same question with less authoring.
- **Mean age is not cycle time.** The mean age of the items in a stock is
  length-biased (`E[W²] / 2E[W]` in a stationary system, not `E[W]`), and in a
  transient it depends on the age mix of recent arrivals: a stall first holds
  back young items, so mean age *dips* before it climbs. It describes the stock
  well and is a poor cause. The exit rate is early and specific; age is late and
  can change sign inside the window.

### How RCA decomposes an accumulating stock

Window-over-window, the gap the engine explains is `mean_analysis(S) −
mean_reference(S)`. For a stock that is not "about the analysis window": it is
a tent-weighted sum of the net flows across both windows, rising from 0 to
`(m−1)/m` over the reference window and falling from 1 to `1/n` over the
analysis window (design §3.1). So the engine replays the identity instead of
differencing two means:

1. Start from the stock's measured level at the end of the period **before** the
   reference window (`accumulation.opening`). That period must exist; the
   default reference window leaves room for it, and an explicit one that does
   not is refused by name (the target) or reported `attribution_failed` (any
   other node).
2. **Momentum** (`components.momentum`) is the replay with every path held at
   its reference-window value (an exit rate at its `Σ outflow / Σ S[t-1]`
   aggregate). It is what the stock would have done anyway, given where it
   started: in Form R, relaxing toward `Σ inflow / h`; in Form F, the
   `N̄ · (m + n)/2` of a stock growing at a steady net flow `N̄` with nothing
   having changed.
3. **Each path is a Shapley player.** A coalition replays with its members at
   their actual values and everyone else at baseline; its value is that
   replay's gap minus momentum. Exact Shapley over the paths gives each one's
   `contributions` row, with `path` naming its role (`inflow`, `outflow` or
   `exit_rate`). In Form F the identity is linear, every interaction is zero,
   and each row is just that path's tent-weighted deviation. In Form R the exit
   rate multiplies the stock, so inflow and exit rate interact, and Shapley
   splits the interaction between them.
4. `momentum + Σ paths` is the replayed gap (`accumulation.replayed_gap`), and
   `unexplained = gap − replayed gap`: how far the measured stock departs from
   what its declared flows put there, weighted the way the window means weight
   it. Measured in Form F and Form R with outflows; zero by definition in
   implied Form R.

**Players are paths, never periods.** Shapley over `(path, period)` pairs would
attribute "which week" exactly, at `2^(paths × periods)` cost, and impose a
convention on cross-period interactions nobody would defend. At most 10 paths
are allowed (rule 4); the parser refuses an 11th with the intermediate-sum
remedy.

**Momentum is a component, not a player.** The starting level is not something
that changed in the window; it is the consequence of flows before it, which the
reference already contains. Made a player, it would take credit for part of what
the exit rate did (design §3.3, Appendix A.2). As a component it reads like
`trend`: real, estimated, and nobody's fault. It is never ranked.

**How to read momentum.** A large momentum means the stock was already moving
before anything changed in the windows: still filling after an earlier surge,
still draining after an earlier stall, or growing because inflows exceed
outflows at steady state. It is a reason to look *earlier* than the reference
window, not a cause inside it. A momentum near zero says the stock was at rest,
so the paths account for the whole move.

**Intervals.** The decomposition is exact arithmetic on observed series, like a
formula node's, and the point estimates are the exact Shapley values. Its
uncertainty is in the baseline: each path's reference-window value. The interval
on momentum and on each path comes from resampling the reference periods with
the same circular block bootstrap every other window uses, jointly across paths.
A one-period reference withholds every interval under
`ci_status: degenerate_single_period`.

**The equilibrium block (Form R).** `accumulation.equilibrium` reports, per
window, the steady state `Σ inflow / h` the stock was relaxing toward, the exit
rate, and the e-folding time `−1 / ln(1 − h)` periods (about `1/h`). On the
seeded stall it moves from 151 to 237 while the e-folding time goes from 2.5 to
4.2 weeks: the target jumps at once, and the stock takes weeks to follow.

**Ranking.** `ranked_causes` scores a node by everything that reached it, so an
ancestor could never outscore its child, and a stock would always rank above the
exit rate that moved it. An accumulating stock is therefore ranked on what its
paths leave to it, its score times `1 − Σ` its paths' hop weights: the momentum
and the residual, its own. On the seeded stall, with a formula child as the
target, the exit rate ranks first (0.95) and `open_deals` second (0.03). This
is the same triage heuristic as before, with the double count removed for this
one kind of node; it is still not a probability.

**What window-over-window cannot see.** A stall that began in the second half of
the reference window has already lowered the reference exit rate, so part of it
is in the baseline and the path's row understates it. Choose the reference from before the incident. Innovation-mode
RCA (`knowledge/innovation_rca_design.md`) will read a stock's departure against
its forecast instead; accumulation in that mode is design phase 4, not built.

**The residual fit.** `POST /analyze` on an accumulating stock fits its
identity's residual the way it fits a fetched formula's (`fitted_quantity:
formula_residual`), so a standing mismatch lands in the level and a sudden one
in the departure. An implied Form R stock has no residual and is refused with
that reason. RCA never needs this fit.

### What-if: the steady state

A what-if is steady-state. For a Form R stock the steady state is Little's law,
`S* = Σ inflow / h`, and a sustained change moves it from one equilibrium to the
other: cutting the exit rate 20% raises `S*` by 25%. The node's `steady_state`
block carries both equilibria, both exit rates and, per equilibrium, the
e-folding time and `periods_to_95pct` (`ln 20 ≈ 3` e-folding times), and a
`time_to_equilibrium` warning says it in words. The delta is equilibrium to
equilibrium; the observed baseline beside it need not be an equilibrium.

That time is part of the answer. Open deals turning over every five weeks
settle in about fifteen weeks; a subscriber base churning 2% a month has an
e-folding time of about four years, and a steady state that far off describes a
business nobody will see this year.

A **Form F** stock has no steady state: with no exit rate pulling it back, a
sustained change in its net flow adds the same amount every period without
limit. A scenario that moves any of its flows is refused by name, with the
remedy (intervene on the stock itself, or declare an exit rate if what leaves
is a share of what is there). Pinning the stock itself is a do-operator on a
level and is allowed.

## Reading cold-start output

A tree with `provider: none` runs what-if simulations with **zero data**.
Every input is a stated belief, and the output must be read that way.

**Where the numbers come from.** Each non-formula node's operating point is
its asserted `baseline`: `[low, high]` read as the central 90% interval of a
Normal (or of a LogNormal with `distribution: LogNormal`, on the log scale),
sampled per draw and **truncated to the node's declared `plausible` bounds**
by rejection resampling, so a `min: 0` belief cannot draw a negative customer
count and nothing piles up on the bound. Formula nodes derive theirs from
parents per draw, so identities hold exactly under the stated beliefs. Each
probabilistic edge's slope is sampled directly from its YAML prior in
business units: with nothing to fit, the prior *is* the coefficient
distribution. Propagation, do-operator semantics, and the Shapley source
decomposition are identical to fitted mode; the response says
`mode: "cold_start"`.

**One refusal to know about.** A formula that *divides* by a belief whose
draws cross zero is refused, with the divisor and the remedies named. The
Monte-Carlo mean of such a ratio does not exist. The sample mean is whatever
the seed's nearest-zero denominator makes it, which is how an ordinary
order-of-magnitude belief ("2 to 40 signups a month") once produced a $2.1M
CAC. The centre stays a mean rather than switching to a median because the
mean is linear: it is what keeps per-source contributions summing exactly to
the delta, on this surface as everywhere else. Declare a `plausible` floor
above zero on the divisor, or state the belief as a `LogNormal`, whose
support excludes zero by construction.

**What the intervals mean.** A fitted 95% CI summarizes a posterior, belief
disciplined by data. A cold-start 95% CI summarizes *only your stated
beliefs composed coherently through the tree*. It answers "if my ranges are
honest, where does the outcome land?", never "what does the evidence say?".
Wide intervals are the feature: they are the truth about a business with no
history, made explicit instead of hidden behind a spreadsheet's single
confident number. Per-node `baseline_ci_95` is the belief interval around
that node's operating point.

**How to use it.** Comparing scenarios (two pricing trees, two growth
assumptions) compares belief distributions, a valid and useful comparison. The
source waterfall doubles as sensitivity analysis: the beliefs that dominate
the outcome's spread are the ones worth measuring first. What cold-start
output can never do is confirm a belief. Only data can, and when it arrives
the same YAML priors feed `fit_metric` and posteriors take over with no
config changes.

**Honesty flags.** Extrapolation warnings come from the tree's declared
`plausible` bounds (there is no history to compare against); a node with no
bounds is never flagged, which means *unchecked*, not *safe*. The
`non_physical` flag is unaffected by the mode: a `share: true` rate is bounded
to `[0, 1]` because that is what the metric *is*, so it holds with no data as
readily as with two years of it. Belief draws
are sampled independently per edge and per baseline. Correlated beliefs
("if price lands high, conversion lands low") are not represented, so
intervals may be too narrow or too wide where beliefs co-vary. Both caveats
ship in every cold-start response.

## Assumptions and limitations to keep in mind

1. **The DAG is your hypothesis.** breakdown quantifies relationships along
   the edges you declared; it does not discover edges, detect confounders, or
   prove causality. An effect routed through an unmodeled path will show up as
   `unexplained` or get misattributed to a correlated parent.
2. **Relationships are linear and (unless lagged) contemporaneous.** A parent
   whose true effect is nonlinear or delayed by an unmodeled lag will look
   weaker than it is.
3. **Trend can absorb signal.** A flexible random-walk trend can explain a
   child's slow drift as "trend" instead of "parent", widening β's credible
   interval. breakdown now defaults to a **tight** step-size prior
   (HalfNormal(0.05) in z-scored space) precisely to avoid this, so β stays
   sharply identified in the common case. If a node genuinely has fast level
   changes its parents don't capture, loosen the prior for that node with
   `trend: {sigma: ...}` in the YAML, and watch for a β CI that straddles zero
   as the sign that the trend is now competing with a parent. The same
   caution applies with more force to `trend: {kind: local_linear}`: a slope
   explains steady growth directly, which is exactly what a growing parent
   would otherwise be credited with. If the level
   change is a **known, dated step** rather than a wander — a price flip, a
   policy change — loosening the trend is the wrong knob: declare it as an
   [intervention](#declared-interventions-a-step-the-author-dates-and-the-model-sizes)
   and the model sizes it on its own coefficient instead of smearing it over
   the level and the parents.
4. **Seasonality needs data to be identified.** A `period: 365` component on
   100 days of data is unidentifiable and will soak up degrees of freedom.
   Only declare seasonality your window can actually see (≥2 full periods
   inside the *fit* window, which for RCA ends at `analysis_start`). The fit
   reports both failure modes in `seasonality_warnings`: too little data for
   the period, and harmonics the period itself cannot support (a cycle needs
   more than two grain steps to be told apart from the level, so `period` must
   be ≥ 3 and the second harmonic is dropped below `period: 5`).
5. **Window means hide within-window shape.** A spike-and-recover pattern and
   a level shift can have the same window mean. Choose windows that isolate
   the regime you care about, and look at the time-series panel.
6. **NUTS is the default; ADVI is an opt-in, and PSIS k̂ is what keeps that
   choice honest.** NUTS is exact MCMC and reports convergence diagnostics
   (R̂ < 1.05 is healthy), computed over the parameters it samples — not over
   the per-period `trend`, which is drawn exactly from its posterior after
   sampling and so has nothing of its own to converge. ADVI is a mean-field variational approximation:
   faster, and — on this engine's model — measurably wrong. Every path that
   fits on your behalf (`POST /rca/{name}`, `POST /simulate`,
   `POST /analyze/{name}`, and the MCP tools) samples with NUTS unless you
   pass `?inference_method=advi`.

   **Why the default is not the fast one.** This engine's model carries one
   latent trend state per fitted period, strongly correlated with its
   neighbours. A factorized Gaussian cannot represent that, and the
   measurement is not marginal: against the conventional 0.7 bar, mean-field
   scored 10.18 ± 1.04 / 1.07 ± 0.19 / 0.85 ± 0.17 / 1.36 ± 0.22 on the demo
   tree's four learned nodes (each ± is k̂'s own standard error, below),
   1.04 on the bundled jaffle tree's one, and 1.26 / 0.88 / 1.11 / 10.43 on a
   second demo window. The same diagnostic returns 0.31 on a posterior
   mean-field *can* represent, 0.95 on Neal's funnel and 4.1 on a collinear
   ridge, so this is the model's geometry rather than a defect in the check.
   And the cost argument did not hold up either: the 106-metric B2B
   reference tree — the widest here — contains exactly five probabilistic
   fits, and fitting all five over the full window measured **31.3s under
   ADVI against 28.0s under NUTS**. Exact sampling was the *faster* of the
   two, on four of the five nodes, while ADVI flagged all five `suspect` and
   NUTS returned four of five `ok`. The approximation does still save time on
   the shorter windows an RCA fits — but tens of seconds, against every
   published coefficient. Roadmap S1 (2026-08-18) and S2 (2026-08-22) carry the
   full measurements.

   **What that buys.** The failure is not only that a rejected approximation's
   intervals are too narrow; its *coefficients* land in the wrong place, and
   not by a predictable amount or in a predictable direction. Measured on the
   demo tree: one contribution moves from −108.2 to −68.8 between the two
   samplers, another from −0.049 to −0.077 of its target's gap — 37% and 57%,
   in opposite directions. What is consistent is that the approximation
   collapses the latent trend's window delta toward zero; the coefficient then
   absorbs the discrepancy along whichever way that node's trend-vs-β ridge
   runs. Nothing in the payload lets you correct for it by hand. On one of
   those edges the coefficient's interval also changes verdict: the
   approximation's 95% HDI on β straddled zero and the exact fit's excludes
   it. So a rejected approximation is not reliably *over*-confident — on a
   ridge it can be under-confident about an effect that is really there.

   **When you do ask for ADVI**, every variational fit is scored with **PSIS
   k̂** (Yao et al., 2018), which measures how far the approximation sits from
   the posterior it approximates — not whether the optimizer stopped, which is
   a different and much weaker question. It appears as `khat` with a band in
   `khat_status`, on the fit's diagnostics, on every RCA and what-if node,
   over MCP, and in the UI beside R̂:

   | `khat_status` | k̂ | What it means |
   |---|---|---|
   | `ok` | ≤ 0.5 | The approximation is close. Read the intervals normally. |
   | `suspect` | ≤ 0.7 | Measurably off — the importance ratios have no finite variance. Read the intervals as approximate. |
   | `unusable` | > 0.7 | Not close, and not fixable by reweighting. **The intervals are not evidence about how wide the real ones are.** |
   | `unavailable` | — | The check could not run. An unchecked fit, not a clean one. |

   **k̂ is itself an estimate, and it reports its own error.** It is fitted to
   the tail of 1,000 sampled importance ratios — 95 tail points, in ArviZ's
   parameterization — so it has sampling error like any other estimate, and
   that error is not small: `khat_se` is roughly 0.15 near the 0.5 bar and
   0.2 near k̂ = 1, which is most of the width of the `suspect` band itself.
   Where k̂ lands closer to a band edge than to its own standard error, the
   fit carries **`khat_borderline: true`** and the warning names the bands the
   estimate cannot separate — all three of them where k̂ is within one error of
   *both* edges, which a 0.2-wide `suspect` band makes easy. `fit_quality`
   goes `suspect` there too, including from an `ok` k̂, because "not shown to
   be far from the posterior" is not the same as "shown to be close to it".
   Read a borderline node as the worst band it reaches. One of the demo tree's own nodes is in exactly
   this position: `trial_conversion_rate` scores k̂ 0.85 ± 0.17, which is
   `unusable` on the point estimate but does not separate `unusable` from
   `suspect`.

   Buying that error down is expensive and the engine does not: the Pareto
   tail grows as √n, so the error falls as n^(−1/4) and halving it costs
   16× the draws. Reporting it costs nothing and is what lets you see when a
   band is a coin flip. (Roadmap S22; the same route also seeds its fit, so
   the same request twice now returns the same k̂ — before 2026-08-27 it did
   not, and two consecutive calls on `customer_churn_rate` returned 1.23 and
   1.91.)

   A NUTS fit has **no** `khat_status`, and that absence is not a missing
   check — it is the absence of anything to check. k̂ never triggers a re-fit:
   `inference_method` is a promise about which sampler runs, and a request
   that silently spent 2-20× more than you asked for would be a worse bargain
   than the one you made. Treat `khat_status: "unusable"` as "this fit says
   nothing dependable about this node", in either direction, rather than as
   "these intervals are a bit too tight" — and re-run without
   `inference_method=advi`, or upgrade one node with
   `POST /analyze/{name}?fit_end=<analysis_start>&inference_method=nuts`.

   **Reach for ADVI when exact sampling is genuinely impractical** — a wide
   day-grain tree with many learned edges — and read the k̂ before quoting
   anything it produced.
7. **The default observation model is Gaussian, and a mostly-zero series breaks it.**
   A count can now declare
   [`likelihood: negative_binomial`](yaml-reference.md#likelihood), which has
   no mass below zero and treats zeros as ordinary values; the rest of this
   limitation describes a node that has not, and the cases a declared
   likelihood does not yet cover (currency with many zeros, and more zeros
   than a count's level explains).
   A series that is exactly zero for a long stretch of its fit window, a
   seasonal business's off-season or a spiky count, converges happily —
   convergence diagnostics measure the sampler, not the model. Since the
   posterior predictive check shipped, such a node will often *also* fail on
   `min` and carry `ppc_status: "severe"`, because a Gaussian fitted to a
   floored quantity generates values below the floor; that is the check
   catching the misspecification directly rather than inferring it from a zero
   count. Neither is a substitute for the other: `likelihood_warnings` fires on
   the *shape* of the data whether or not the fit noticed, and the PPC fires on
   what the fit actually does, including on floored series that are never
   exactly zero. The fitted sigma is then a compromise between the
   zero regime and the live one: posterior mass sits on negative values of a
   non-negative series and the intervals mis-state everywhere. When a quarter
   or more of a node's fitted periods are exactly zero, the fit discloses it
   with `likelihood_warnings` on the node, in the RCA table, the export and
   over MCP, and you should read its intervals and components as approximate. The
   count likelihood is the first half of roadmap S20; the zero-inflated half
   is still open, and for a node on the default the warning remains the
   disclosure. A metric declared
   [`sparse: true`](yaml-reference.md#sparse-sources-an-absent-period-is-a-zero)
   gets exact zeros for its absent periods by the tree's own statement, and
   the disclosure fires on those exactly as on observed zeros — correctly,
   since the likelihood is as wrong for a declared off-season as for a
   measured one.
8. **A what-if knows a value is impossible only where the tree says so.** Two
   flags ride on every simulated node. `extrapolation` is empirical — outside
   the loaded history, or outside the declared `plausible` band in cold start.
   `non_physical` says the value cannot exist, and it has exactly two sources:
   a bound the tree declares
   ([`share: true`](yaml-reference.md#grains), which bounds a rate to
   `[0, 1]` at both ends, with or without data), and the conservative
   inference that a metric which has never been negative should not be
   simulated negative. That is the whole list. Nothing is read off the
   *upper* end of history, deliberately: "never observed above X" is a fact
   about the sample, and calling it impossible would flag every genuinely
   ambitious scenario. The cost is that an undeclared share has no ceiling —
   simulate it to 130% and the response will say only that it is above the
   historical maximum. The remedy is one line in the tree.
9. **Correlated parents give a determined sum and an undetermined split.** The
   engine names them (`collinearity_status`, above) rather than hiding the
   problem in two wide intervals, but naming it is all it can do: no
   diagnostic can recover a division of credit the data does not contain. The
   bundled demo carries a deliberate case — `trial_activation_rate` and
   `trial_days_active` measure |r| = 0.86 over the window an RCA fits them on,
   and the resulting split of one gap lands at 0.680, 0.682 or 0.697 depending
   on which linear-algebra library your machine ships, from the *same* seed.
   The pair's total is stable across all three. Read the pair, act on the
   pair, and fix the tree if you need the individual number.
10. **The posterior predictive check grades the model against the window it
   was fitted on, and nothing else.** A `ppc_status: "ok"` says this model
   reproduces *this* history on four summaries — not that it will forecast, not
   that the DAG is right, and not that an unmeasured confounder is absent. It
   is also an in-sample check: the local-level trend carries one latent per
   period, so a model flexible enough to track anything would in principle be
   able to pass by tracking noise. The tight step-size prior (limitation 3) is
   what keeps that from happening in practice, and the residual statistics are
   chosen to measure what the trend cannot absorb — but a node with a
   deliberately loosened `trend: {sigma: ...}` buys back that flexibility and
   should have its PPC read as correspondingly weaker evidence. Four statistics
   is also not all the ways a model can be wrong; an `ok` is the absence of
   four specific failures, not a certificate.

   **And the verdict depends on how much history the node was fitted on**, in
   the way every goodness-of-fit check does: power to detect a *fixed*
   misspecification grows with the number of fitted periods. The demo tree's
   `trials_started` is a count series throughout — equally misspecified under a
   Gaussian at every window — and its `min` p-value measures 0.076 over 219
   fitted days, 0.012 over 401 and 0.016 over 618, i.e. `moderate` then
   `severe` then `severe`. Nothing about the metric changed; only the evidence
   did. So read `ppc_status: "ok"` on a short fit window as *not yet
   detectable* rather than as *fine*, and do not read an escalation between two
   analyses of the same node as the model having got worse. The verdict is
   evidence about the model, and like any evidence it accumulates.

---

*This document is written and maintained by an AI agent (Claude), with human oversight.*
