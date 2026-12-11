# API reference


Every date parameter is validated as a date at the boundary. Anything that is
not a real `YYYY-MM-DD` is a 422 naming the parameter, never a 500. That
includes an empty string, which a cleared date field in a form submits.

Every route the server answers, its parameters, and what comes back. The UI and
the MCP server are built on these routes and nothing else, so anything either
of them can show you, a `curl` can too.

For installing and running the server see the [README](../README.md); for the
YAML the tree behind these routes is written in see the
[YAML reference](yaml-reference.md); for how to read the numbers they return see
[the model and its assumptions](model.md).

The **tree-scoped** routes below also answer at `/trees/{tree_id}/…` when the
process serves [several trees](deploying.md#serving-several-trees); the bare
paths are aliases for the default tree. The process-wide routes have one form
only. A `run_id` is already unique, and the index and the health probe are
about the whole process rather than one tree.

**Tree-scoped** (each also at `/trees/{tree_id}/…`):

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/meta` | Metric names, data window, provider type, mode (`fitted` \| `cold_start`), per-metric `grains`/`kinds`/`data_through`/`data_from`, fitted models, per-metric `earliest_available` history discovery, and `short_series` — which metrics stop before their grain's reach and by how much, if any (UI bootstrap) |
| `GET` | `/dag` | Full metric DAG (nodes + edges), each node carrying its whole definition, including an accumulating stock's `accumulates` block and, on the exit-rate node the engine adds for a Form R stock, `exit_rate_of` (roadmap S26). `sql` and `bind` come back `null` to a caller that presents no token when one is configured. See [Authentication](deploying.md#authentication) |
| `GET` | `/series` | Every metric's series at its native grain, `{name: {grain, dates, values}}`. One call hydrates the UI's node cards. Mixed-grain trees have no shared date axis, so dates are per metric |
| `GET` | `/metrics/{name}` | Metric definition (its `sql` and `bind` `null` on the same terms as `GET /dag`), time series, posterior summary and fit diagnostics — plus top-level `inference_method` and `fit_end` for the fit those describe (`null` when nothing is fitted), so a reader never infers the sampler from the presence of a k̂ (roadmap C35), and `fitted_parents` / `dropped_parents` — the parent axis the summary's `beta_raw[i]` rows follow, and the parents the fit left out for zero variance (#113; both `null` when nothing is fitted) — and `interventions` / `dropped_interventions`, the declared interventions the fit sized (the axis of `beta_intervention_raw[i]`) and the ones it could not (roadmap S24) — and `fit_window`, `{start, end, n_periods, n_observed, unobserved}`, the periods the fit trained on and how many of them had a value (roadmap S21; `null` when nothing is fitted) |
| `GET` | `/metrics/{name}/query` | The query behind a metric's numbers, when the provider knows it. Optional `dimension` for the sliced form |
| `GET` | `/metrics/{name}/ppc` | The observed-vs-replicated series behind this node's posterior predictive verdict — the arrays the Metric tab plots |
| `POST` | `/analyze/{name}` | Run Bayesian sampling for a metric. A refusal from the fit (too little history, a `fit_end` before the data, a sampler that failed) is a 422 carrying the reason, as on `/rca` and `/simulate` |
| `GET` | `/shapley/{name}` | Shapley attribution for a formula metric |
| `POST` | `/rca/{name}` | Root cause analysis over the metric's ancestors |
| `POST` | `/rca/{name}/slices` | Attribute one metric's gap across a declared dimension's values, the traverse-then-slice follow-up |
| `POST` | `/simulate` | Do-operator what-if scenario (fitted posteriors, or declared beliefs on a cold-start tree) |

**Process-wide:**

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | A one-line "the API is running" banner carrying no tree data. Open even under `BREAKDOWN_REQUIRE_AUTH` |
| `GET` | `/health` | Always 200. `{"status": "ok", provider, metrics, state, data_through, data_through_bounded_by, short_series, sparse_fills, no_nonzero_data}`, or `{"status": "degraded", "error_kind": …, "error": …}` when the default tree can't serve. `data_through` is the date the loaded data runs through — the tree-wide as-of date, the *earliest* of the metrics' last fully covered dates (the anchor the node cards and the goal progress use), kept at the earliest edge even though per-metric windows let analyses that do not read the shortest series run past it, because a max would keep a stale feed looking fresh — so a monitor can alert on a serve whose data has stopped advancing (GitHub #117). `null` when nothing has been fetched yet (`state` is `not_loaded` or `loading` for a lazily loaded directory tree, or the provider is `none`), never a date taken from the requested window: a metric whose loaded series is zero or undefined in every period offers no edge (an empty result is filled to the requested end date, which says where the request ended, not where the data does), so a load in which no metric was observed reports `null` too. `no_nonzero_data` lists those metrics, `[]` when every series has a value. `data_through_bounded_by` names the metric(s) whose edge it is — the feed to widen or repair — and `short_series` is `/meta`'s record of every metric that stops before its grain's reach, `{}` when clean. **These four fields name metrics, so when `BREAKDOWN_API_TOKEN` is set and the request does not present it they are `null` and `withheld` carries their counts instead** (`{data_through_bounded_by, short_series, sparse_fills, no_nonzero_data}`, each the number of metrics named); `data_through` and `status` are never withheld. See [what the open routes carry](deploying.md#what-the-open-routes-carry). `error_kind` is a stable classification (`parse_error` \| `data_load_error` \| `auth_config_error` \| `discovery_error`) and `error` a generic sentence — never the exception text, which can carry the tree's SQL or a provider's hostnames and this route is deliberately open (roadmap C43). The full diagnostic is in the server log, and on the `GET /trees` card for a request that presents the token (for every request when no token is configured). Liveness for orchestrators; the body, not the status code, says whether the tree is degraded. Open even under `BREAKDOWN_REQUIRE_AUTH` |
| `GET` | `/manifest` | Which deployment answered: `{app, version, status, demo?, default_tree, snapshots?}`. `demo` echoes the `BREAKDOWN_DEMO_*` env vars the deploy stamped (slug, vertical, dataset); `default_tree` is `{id, title, provider, metric_count, state}` — deliberately not the full index card: identity only, for every caller, with no metric names and no `load_error` (the same open-route policy `/health` follows); `snapshots` reports count and latest `fetched_at` from the snapshot store. Metadata only. Open even under `BREAKDOWN_REQUIRE_AUTH` |
| `GET` | `/trees` | Every tree: title, owner, metric count, `state` (`loaded` \| `not_loaded` \| `loading` \| `error`), plus `period`/`goal` where declared and `progress` for a loaded tree that has a goal. A tree in `state: error` carries `load_error` and `load_error_kind` (`parse_error` \| `data_load_error`; both `null` otherwise). `load_error` is the parser's or the provider's own message — which can quote generated SQL and the server's path to the tree — unless `BREAKDOWN_API_TOKEN` is set and the request does not present it, in which case it is the classification in a sentence; the top-level `discovery_error` follows the same rule. Reads parsed YAML only and never triggers a data load |
| `POST` | `/trees/{id}/load` | Fetch one tree's data now, and return its updated index card |
| `GET` | `/progress/{run_id}` | Live stage of an in-flight RCA or simulation started with that `run_id` |
| `GET` | `/ui` | Interactive DAG visualization |
| — | `/mcp` | [MCP server](mcp.md) for AI assistants (streamable HTTP); `/mcp/` is the same endpoint, no redirect. Gated by `BREAKDOWN_API_TOKEN` whenever one is set; a refusal is `401` with `WWW-Authenticate: Bearer realm="breakdown"` |

## `GET /meta`

Bootstrap for the UI, and the one place the loaded window is described
honestly. Most of it is flat maps (`grains`, `kinds`, `data_through`,
`data_from`, `earliest_available`, keyed by metric); one field is nested.

**`short_series`** — metrics only ever join against series at their own
grain, and since per-metric windows (#112) that join is an *outer* one: each
metric keeps its own range, and a series shorter than its siblings at either
end bounds only the analyses that read it — a fit of it or of a child, a
window aggregate of it — never the grain. A frozen ad feed that stopped a
fortnight ago, an event table with one row, a channel switched on in March:
each used to narrow every window the tree could analyze, silently. Now the
other metrics keep their range, the load log warns once per grain, and this
field carries the same facts:

```json
{
  "day": {
    "trailing": {
      "reach": "2026-08-26",
      "short": {"paid_spend": {"ends": "2026-08-08", "periods": 18}}
    }
  }
}
```

Keyed by grain, then by edge (`trailing`, `leading`), each edge present only
when some metric falls short there; `{}` when every series agreed on its
range. `reach` is the furthest edge any series at the grain has, and `short`
maps each metric that stops before it to its own edge (`ends` for trailing,
`starts` for leading) and the count of whole periods it is short — all as
period-start labels (a month grain reads `2026-08-01`, matching
`date_start`/`date_end`). `data_through` and `data_from` are the per-metric
complement: each metric's own last and first covered date, so a reader can
see that `paid_spend` runs to 08-08 while the tree runs to 08-26. Nothing is
filled in — an analysis that reads a short metric stops at its edge and the
refusal names the metric, and the remedy is to widen or repair the named
source, or drop it from the tree.

**`sparse_fills`** — the complement, for the one case where filling *is* the
declared answer: a `kind: flow` metric with [`sparse: true`](yaml-reference.md#sparse-sources-an-absent-period-is-a-zero)
says its source emits a row only when something happened, so the load fills
every period with no row — the trailing run included, which is otherwise
trimmed — with `0` by the tree's own statement, and records what it did:

```json
{
  "flip_comms": {
    "first_row": "2026-07-30",
    "last_row": "2026-07-30",
    "leading": 0,
    "interior": 0,
    "trailing": 35,
    "whole_window": 0,
    "filled": 35
  }
}
```

Keyed by metric, present only for metrics where something was filled (a
declared-sparse metric that arrived dense — a dbt metric with a timespine
fill — records nothing); `{}` when none. `first_row`/`last_row` are the
period-start labels of the first and last rows the source actually returned
(`null` when it returned none, in which case `whole_window` counts the whole
spine), the three edge counts say where the zeros went, and `filled` is their
sum. A tail of declared zeros is exactly what a stale feed on such a metric
would also look like; the record is what lets a reader check `last_row`
against what they expect of the source. `data_through` for a sparse metric
reports the window's end, since by declaration the source is complete
through it.

**`warm`** — the background warm of each metric's default analysis
([`BREAKDOWN_WARM=latest`](deploying.md#warming-the-default-analysis)), `{}`
when it is off:

```json
{
  "mode": "latest",
  "status": "running",
  "total": 6,
  "done": 2,
  "failed": {},
  "windows": {"net_new_mrr": {"analysis_start": "2026-07-20", "analysis_end": "2026-07-26"}}
}
```

`status` takes six values:

| `status` | Meaning |
|----------|---------|
| `planning` | Working out which fits the default analyses need. No `total` yet |
| `running` | Fitting. `done` of `total` are finished |
| `done` | Every planned fit was made or recorded under `failed` |
| `failed` | The warm stopped on an error it did not expect (anything but a single fit's refusal). `error` is the error's class and message, and the traceback is in the server log. Fits already made stay cached; serving is unaffected |
| `stopped_cache_full` | The trace budget had no room for a fit nobody had asked for yet, so the warm stopped rather than evicting one somebody had |
| `cancelled` | The process is shutting down |

`windows` is the default analysis window the warm fitted for, per target: the
same window the UI selects when that metric is opened, so an RCA on it is a
cache hit. `failed` (the field) maps `node@fit_end` to the reason a single fit
was refused — too little history, a sampler that failed — and the rest of the
warm carries on. A fit that found the tree busy finishing an abandoned
analysis (the 409 case below) is neither failed nor done: the warm waits and
retries it.

## `GET /metrics/{name}/query`

Never ship a number the engine can't defend. Most providers gave a reader no
way to see what was actually asked of the warehouse, which left every number
unfalsifiable by exactly the person being asked to trust it. This route returns
the query behind a metric, so an analyst can check the number against the
definition they think they have.

When `BREAKDOWN_API_TOKEN` is set and the request does not present it, this
route **refuses with a 403** — the same condition under which `GET /dag`
redacts `sql`/`bind` (roadmap C31; through v0.1.1 it had no gate, handing out
the exact statement `/dag` had just redacted). It refuses rather than nulling
because a redacted `sql: null` would be indistinguishable from a provider
that legitimately has no query.

| Param | Description |
|-------|-------------|
| `dimension` | *(optional)* Show the sliced query for one of the metric's declared `dimensions` instead of the plain one |

```bash
curl "http://localhost:9090/metrics/revenue/query"
curl "http://localhost:9090/metrics/signups/query?dimension=region"
```

```json
{
  "metric": "revenue",
  "dimension": null,
  "provider": "dbt",
  "sql": "SELECT DATE_TRUNC('day', ordered_at) AS date, SUM(order_total) AS value ...",
  "dialect": "duckdb",
  "executed": true,
  "note": null
}
```

- **`sql: null` is a real answer, not an error.** The `mock` provider synthesizes
  its data, and the `local`/`cloud` semantic-layer providers hand a metric name
  to someone else's planner and never see SQL. `note` says which case it is.
  "We never see the query" and "no query is run" are different facts about how
  much a reader can verify, so the response keeps them apart instead of
  flattening both to *unavailable*.
- **`executed`** distinguishes the statement that *ran* from the statement that
  *would* run for the loaded window. A snapshot hit serves the number without
  executing anything; the binding still determines it exactly, so the query is
  real provenance either way. You are told which, rather than left to assume.
  `note` repeats it in words.
- `warehouse` returns the author's own `sql`; `dbt` returns what it generated;
  `SnapshotFetcher` delegates to whichever provider it wraps.
- 404 for an unknown metric, or a `dimension` the metric doesn't declare.

## `GET /metrics/{name}/ppc`

The per-period evidence behind `ppc_status` (roadmap S10): the series the node
was fitted on, and the quantiles of the series its own fitted posterior
generates. No parameters. Answers about the same fit
`GET /metrics/{name}` summarizes.

```json
{
  "metric": "trials_started",
  "ppc_status": "severe",
  "band": {
    "dates": ["2024-06-01", "..."],
    "observed": [18.0, "..."],
    "quantiles": {"lo95": 0.025, "lo50": 0.25, "median": 0.5, "hi50": 0.75, "hi95": 0.975},
    "replicated": {"lo95": [...], "lo50": [...], "median": [...], "hi50": [...], "hi95": [...]},
    "outside": [12, 47, "..."],
    "n_draws": 500,
    "n_periods": 790,
    "n_observed": 790,
    "unobserved": [],
    "fitted_quantity": "metric",
    "reason": null
  },
  "reason": null
}
```

- Every array is `n_periods` long and in the **raw units of the fitted
  quantity**. `fitted_quantity` is `"metric"` or `"formula_residual"` — a
  formula node fits `observed − formula(parents)`, so plotting its band against
  the metric's own history would put two different quantities on one axis.
- `dates` are the **fitted** periods, at the node's own grain, after the lag
  trim and the `fit_end` cut. For a model fitted by an RCA that window stops
  before the analysis window; `observed` travels with the band rather than
  being joined client-side against `/metrics/{name}`'s `time_series`, which
  covers the loaded window instead.
- On a fit that ran through undefined periods (roadmap S21), `observed` and
  every `replicated` array are `null` at each unobserved period. The arrays
  still span the calendar, so `dates` lines up. `unobserved` lists those
  periods by index, and `n_observed` counts the rest. The check compared
  nothing at an unobserved period, and the chart draws a gap there. Both
  fields are present on every band: `unobserved: []` and
  `n_observed == n_periods` on a fully observed fit.
- `outside` indexes the periods where `observed` falls outside `lo95`/`hi95`.
  It carries no threshold and no status of its own — about 5% of periods fall
  outside a 95% band when the model is right, so the count is a description of
  the picture, not a second verdict. `ppc_status` is the verdict.
- Three answers, all **200**, because "no band" is information rather than an
  error: `ppc_status: null` with `band: null` means no fit is cached (nothing
  was checked); a `band: null` with a `reason` means a fit exists and the check
  or the band could not be produced (unchecked, and the reason says why); a
  `band` means the arrays are real. 404 only for an unknown metric.

It is a separate route because it is the one payload here that scales with the
fitted window — 88 kB of JSON on an 790-day node against ~600 bytes for the
`ppc` verdict block — and `GET /metrics/{name}` is fetched once per fitted
metric by the UI's own bookkeeping. For the same reason the band is **not** on
any RCA or what-if node and not on any MCP payload: `ppc_status` and
`ppc_warnings` travel there, and the series stays here.

## `POST /analyze/{name}`

Query parameters:

| Param | Default | Description |
|-------|---------|-------------|
| `inference_method` | `nuts` | `nuts` (full MCMC) or `advi` (variational inference, faster but measurably less accurate — see [`docs/model.md`](model.md#assumptions-and-limitations-to-keep-in-mind)). Every route takes you at your word: an `advi` fit is never re-run as NUTS behind your back, and it reports its PSIS k̂ in `diagnostics` so you can see how far off it landed. Same values and same default on `POST /rca/{name}` and `POST /simulate`. |
| `draws` | `500` | Posterior draws, which buy different things per method. Under `nuts` this is draws per chain after `tune` discarded steps, so 500 × 4 chains = 2,000 draws, and more of them tighten the Monte-Carlo error. Under `advi` the optimization is a fixed 20,000 steps regardless. There it only sets how many samples are drawn from the already-fitted approximation, so more is nearly free and does not make the answer more accurate. |
| `tune` | `1000` | Warm-up steps, discarded (NUTS only). This is where NUTS adapts its step size and mass matrix, so it is not a cosmetic tail: a fit warmed up differently is a different posterior. The default is the engine's single budget, shared with `POST /rca/{name}` and `POST /simulate` — through to v0.1.1 this route declared `500` while the analysis routes warmed up for `1000`, so the same node over the same window answered differently depending on which route you asked through. |
| `chains` | `4` | Number of NUTS chains (NUTS only) |
| `fit_end` | none | Exclusive date cutoff (`YYYY-MM-DD`). The fit uses only rows before it. Defaults to the full window; pass the analysis-window start to reproduce what RCA fits. |

The fit is **seeded**, like the ones `POST /rca/{name}` and `POST /simulate`
run: the same request twice returns the same posterior and the same
diagnostics. Through v0.1.1 this route passed no seed while both analysis
routes did, so an `advi` fit here reported a different PSIS k̂ each time it
was asked (1.23, then 1.91, on one demo node).

```bash
# Full MCMC — the default
curl -X POST "http://localhost:9090/analyze/order_count?draws=1000"

# Fast variational inference, when exact sampling is impractical.
# Read the k̂ it reports before quoting anything it produced.
curl -X POST "http://localhost:9090/analyze/order_count?inference_method=advi"
```

The response's `diagnostics` block carries the engine's verdict on the fit.
NUTS reports `max_rhat`, `divergences` and `min_ess_bulk` — R̂ and ESS over
the parameters the sampler draws, not the per-period `trend`, which is
recovered exactly from them after sampling (roadmap S25); a variational fit
reports `elbo_drop` (did the optimizer settle?) and **`khat` / `khat_status`**
(did it settle anywhere near the posterior?) — the PSIS diagnostic of Yao et
al. (2018). `khat_status` is one of `ok` (k̂ ≤ 0.5), `suspect` (≤ 0.7),
`unusable` (> 0.7 — the intervals are not evidence about how wide the real
ones are) or `unavailable` (the check could not run — an unchecked fit, not a
clean one). Anything other than `ok` also carries `khat_warnings`, a list of
self-contained sentences. A NUTS fit has no `khat` at all, and that absence is
not a missing check: NUTS samples the posterior rather than approximating it.

k̂ is itself estimated from a finite sample, so it travels with its own error:
**`khat_se`** is its Monte-Carlo standard error (null where the estimate has
one but its error is not computable — never zero, which would claim exactness),
and **`khat_borderline`** is `true` when k̂ is within one `khat_se` of a band
edge. `khat_status` still names the band the point estimate falls in; the flag
is what says that band is not resolved, and a `true` there means read the worse
of the two adjacent bands. `fit_quality` stays the two-valued gate
(`ok` | `suspect`) and goes `suspect` when either check fails — including on a
borderline `ok` k̂, which has not shown the approximation to be close. Full
interpretation in
[`docs/model.md`](model.md#assumptions-and-limitations-to-keep-in-mind).

Whichever sampler ran, every fit also reports **`ppc_status`** — `ok`,
`moderate`, `severe` or `unavailable` — plus `ppc` (the evidence: `n_draws` and
every `statistics` entry with its `statistic`, two-sided `p_value`, `observed`,
`replicated_mean` and band) and, when anything was flagged, `ppc_warnings`. It
is a posterior predictive check: series are simulated from the fitted posterior
and compared with the fitted series on `min`, `max`, `resid_max` and
`resid_acf1`. Unlike the collinearity fields below, **`severe` does move
`fit_quality` to `suspect`** — and on a NUTS fit it is the only thing that can,
so `suspect` there means the model is wrong for the data rather than that the
sampler struggled. See [the model guide](model.md#can-the-model-generate-its-own-data), and
[`GET /metrics/{name}/ppc`](#get-metricsnameppc) for the per-period series behind
the verdict.

A fit of a metric that declares a [`likelihood`](yaml-reference.md#likelihood)
other than the default also reports **`likelihood`** (its name) and
**`level: "explicit_latent"`**: the declared noise model rules out the exact
shortcut a Gaussian fit uses for its trend, so the trend was sampled period by
period and the fit took longer. Both keys are absent on a metric that declares
none. A `negative_binomial` fit's `summary` has `nb_overdispersion` where a
Gaussian's has `sigma_obs`.

Every fit reports **`n_periods`** (the fitted calendar periods) and
**`n_observed`** (how many of them had a value the likelihood conditioned on),
equal on a fully observed fit. A period is unobserved when the metric is
undefined there (a rate whose denominator was zero), when a parent it
regresses on is undefined there at its lag, or, on a formula node, when the
residual is not finite. The fit runs through such periods rather than refusing
(roadmap S21). When any period was unobserved the fit also reports
**`unobserved`**, which is `{n_unobserved, share, by_series, dates,
dates_truncated}`. `by_series` maps each series to how many periods its gap
cost, with `<formula>` for a non-finite residual. `dates` holds the first 20.
It also reports **`unobserved_warnings`**, one sentence. None of these move
`fit_quality`. A fit more than half unobserved, or with fewer than 10 observed
periods, is refused with a 422 naming the counts. See
[`docs/model.md`](model.md#fitting-through-undefined-periods).

Whichever sampler ran, a fit with two or more parents also reports
**`collinearity_status`** — `ok`, `moderate`, `high` or `unavailable` — plus
`collinearity` (the evidence: `max_abs_correlation`, the flagged `pairs` with
their correlations, and the flagged `vif` entries) and, when anything was
flagged, `collinearity_warnings`. It measures whether the parents move
together over the window the model trained on, i.e. whether the per-parent
*split* of this node's gap is a quantity the data determines at all. It does
**not** move `fit_quality`: a collinear fit is a correct fit that is properly
unsure about the split. A node with fewer than two parents carries none of
these fields, because there is no split to be unstable. See
[`docs/model.md`](model.md#parents-that-move-together).

The response also carries **`fitted_parents`** and **`dropped_parents`**, and
so does `GET /metrics/{name}`. A parent whose series is constant over the fit
window is left out of the regression rather than failing it (#113): a
constant column is not identified and says nothing about how the metric moved,
so the other parents' coefficients are unchanged by its absence. `fitted_parents`
is the list the posterior summary's `beta_raw[i]` rows follow — the
definition's parents, in order, minus any dropped — and `dropped_parents` is a
list of `{"parent", "reason"}` (empty when nothing was dropped). Index the
summary by `fitted_parents`, never by `definition.parents`. A node whose parents
are *all* constant is refused (422) with a reason that says so. See
[`docs/model.md`](model.md#a-parent-that-does-not-move).

The same two facts for declared **interventions** (roadmap S24) travel as
**`interventions`** and **`dropped_interventions`**, here and on
`GET /metrics/{name}`. `interventions` is the axis of the summary's
`beta_intervention_raw[i]` rows — the node's `interventions:` in YAML order,
dates snapped to its grain, minus any dropped — as
`{"name", "date", "kind", "until", "learn_from"}`; each coefficient is the
step's size in the metric's own units. `dropped_interventions` lists the ones
whose indicator was constant over the fit window, each
`{"intervention", "date", "kind", "reason"}`, the reason saying whether it fell
outside the window or covered all of it and where its effect is. A separate
axis from `fitted_parents`, never appended to it. The fit's `ppc` block gains
`conditioned_on_interventions`, the names the mean function contained when the
replicates were drawn. See
[`docs/model.md`](model.md#declared-interventions-a-step-the-author-dates-and-the-model-sizes).

## `GET /shapley/{name}`

Returns how much of the target metric's gap between two time windows is attributable to each parent. Requires a `formula` on the metric definition.

Query parameters:

| Param | Description |
|-------|-------------|
| `analysis_start` | Start of the analysis window (`YYYY-MM-DD`) |
| `analysis_end` | End of the analysis window (`YYYY-MM-DD`) |
| `reference_start` | *(optional)* Start of the baseline window (`YYYY-MM-DD`) |
| `reference_end` | *(optional)* End of the baseline window (`YYYY-MM-DD`) |

Omit both reference dates (passing exactly one is a 422) and the engine
defaults to the matched adjacent block: the window ending the day before
`analysis_start`, 4× the analysis length (min 28 days, whole weeks when
seasonality is in the target's scope), clamped to the loaded data. The
response echoes the resolved `reference_window`/`analysis_window` and sets
`reference_defaulted`. The reference is only the comparison baseline; the
model always fits on all loaded history before `analysis_start`. See
[model.md](model.md).

Example response:

```json
{
  "target": "revenue",
  "formula": "order_count * average_order_value",
  "grain": "day",
  "effective_windows": {
    "reference": {"start": "2024-01-01", "end": "2024-02-15", "n_periods": 46},
    "analysis": {"start": "2024-02-16", "end": "2024-04-09", "n_periods": 54}
  },
  "baseline": 50000.0,
  "actual": 42000.0,
  "gap": -8000.0,
  "attribution": {
    "order_count": -6200.0,
    "average_order_value": -1800.0
  },
  "decomposition": {
    "order_count": {"means": -6100.0, "covariance_analysis": -80.0, "covariance_reference": 20.0},
    "average_order_value": {"means": -1700.0, "covariance_analysis": -80.0, "covariance_reference": 20.0}
  }
}
```

`baseline` and `actual` are each the mean of the formula evaluated period by period, at the target's grain, over the reference and analysis windows respectively, so both windows' within-window co-movement of the parents is included. `gap = actual − baseline`. Each `attribution` value is the sum of three exact Shapley games, reported per parent in `decomposition`: `attribution = means + covariance_analysis − covariance_reference` (the window-means bridge plus the parent's share of each window's within-window co-movement term). The attributions sum to `gap` exactly. Windows are snapped to whole periods at the target's grain (`effective_windows`); a window with no whole period is a 422.

## `POST /rca/{name}`

Walks the ancestor DAG of `name` and attributes the change between a reference window and an analysis window to upstream metrics. Any probabilistic node in scope that hasn't been fit yet is fit on demand and its trace is cached (a second call is much faster). Those fits use **NUTS** unless you pass `?inference_method=advi`, and a cached fit is reused only when it is at least as good as the one your request would produce — a NUTS fit answers an `advi` request, but an approximation cached by someone else's triage run does not silently answer yours.

Expect the first call on a cold cache to take a few seconds to about a minute per learned node, depending on how much history it has. That is the trade the default makes: mean-field ADVI fails its PSIS check on essentially every real node in this engine and moves point estimates by tens of percent, so exact sampling is what the numbers are worth. `?inference_method=advi` is there for a tree wide or fine-grained enough that NUTS is genuinely impractical; every node it fits then carries its k̂ and the warning that goes with it.

Query parameters (`YYYY-MM-DD`): `analysis_start` and `analysis_end` are
required; `reference_start` and `reference_end` are optional. Omitting both
uses the matched adjacent block, exactly as on `GET /shapley/{name}` above,
and the response carries `reference_defaulted`. `inference_method` (`nuts` |
`advi`, default `nuts`) picks the sampler for any node this call has to fit;
`run_id` opts into progress polling.

```bash
# explicit reference
curl -X POST "http://localhost:9090/rca/revenue?reference_start=2024-01-01&reference_end=2024-02-15&analysis_start=2024-02-16&analysis_end=2024-04-09"
# defaulted reference
curl -X POST "http://localhost:9090/rca/revenue?analysis_start=2024-02-16&analysis_end=2024-04-09"
# triage speed on a wide tree, with k̂ reported per node
curl -X POST "http://localhost:9090/rca/revenue?analysis_start=2024-02-16&analysis_end=2024-04-09&inference_method=advi"
```

Trimmed response:

```json
{
  "target": "revenue",
  "reference_window": {"start": "2024-01-01", "end": "2024-02-15"},
  "analysis_window": {"start": "2024-02-16", "end": "2024-04-09"},
  "nodes": {
    "revenue": {
      "status": "ok", "status_reason": null, "grain": "day",
      "effective_windows": {
        "reference": {"start": "2024-01-01", "end": "2024-02-15", "n_periods": 46},
        "analysis": {"start": "2024-02-16", "end": "2024-04-09", "n_periods": 54}
      },
      "baseline": 25000.0, "actual": 27000.0, "gap": 2000.0, "relative_change": 0.08,
      "attribution_method": "shapley",
      "ci_status": "ok",
      "unexplained": 12.0, "unexplained_status": "measured",
      "components": null,
      "contributions": [
        {"parent": "order_count", "estimate": 1600.0, "share_of_gap": 0.8,
         "ci_95": [1450.0, 1740.0], "prob_same_direction": 0.998,
         "prob_same_direction_censored": true},
        {"parent": "average_order_value", "estimate": 388.0, "share_of_gap": 0.19,
         "ci_95": [210.0, 560.0], "prob_same_direction": 0.99}
      ]
    },
    "order_count": {
      "status": "ok", "grain": "day",
      "effective_windows": {
        "reference": {"start": "2024-01-01", "end": "2024-02-15", "n_periods": 46},
        "analysis": {"start": "2024-02-16", "end": "2024-04-09", "n_periods": 54}
      },
      "baseline": 500.0, "actual": 540.0, "gap": 40.0, "relative_change": 0.08,
      "attribution_method": "posterior",
      "inference_method": "nuts",
      "fit_quality": "ok",
      "khat": null, "khat_se": null, "khat_status": null,
      "khat_borderline": null, "khat_warnings": null,
      "ci_status": "ok",
      "unexplained": 1.4, "unexplained_status": "measured",
      "components": {
        "trend": {"estimate": 0.5, "ci_95": [-1.1, 2.2]},
        "seasonal": {"estimate": 0.1, "ci_95": [-0.6, 0.8]}
      },
      "contributions": [
        {"parent": "daily_sessions", "estimate": 38.0, "share_of_gap": 0.95,
         "ci_95": [30.0, 46.0], "prob_same_direction": 0.99}
      ]
    }
  },
  "ranked_causes": [
    {"metric": "order_count", "score": 0.8, "via": "revenue"},
    {"metric": "daily_sessions", "score": 0.76, "via": "order_count"}
  ]
}
```

Every fitted (`attribution_method: "posterior"`) node also reports which model produced its numbers and how much that model can be trusted: `inference_method`, `fit_quality` (`ok` | `suspect`), and the PSIS fields `khat` / `khat_se` / `khat_status` / `khat_borderline` / `khat_warnings` described under [`POST /analyze/{name}`](#post-analyzename). On the NUTS default they are `null` throughout. Where they are not — because the request asked for `advi` — read `khat_status` before quoting a `ci_95` from that node: `unusable` means the interval is not a measurement of the real one, and `khat_borderline: true` means the check could not separate that verdict from the next band along.

Every fitted node also carries `ppc_status` / `ppc` / `ppc_warnings`, described under [`POST /analyze/{name}`](#post-analyzename). On `severe`, that node's model does not reproduce the series it was fitted on, so its contributions and `share_of_gap` are conditional on a likelihood the data argues against — read the direction, not the magnitude. `severe` also sets that node's `fit_quality` to `suspect`.

A fitted node with two or more parents also carries `collinearity_status` / `collinearity` / `collinearity_warnings`, described under [`POST /analyze/{name}`](#post-analyzename). On `moderate` or `high`, the node's per-parent `contributions` are a split the data does not fully determine: read the flagged parents as one cause and do not rank them against each other. The fields are absent (null) on nodes with fewer than two parents.

A fitted node whose fit left a parent out carries **`dropped_parents`**, a list of `{"parent", "reason"}` (`null` when nothing was dropped). A parent constant over the fit window has no identified coefficient and no information about the gap, so it is dropped from the regression rather than failing the node (#113); the remaining parents' `contributions` are exactly what they would be with it present, but there is **no row for the dropped parent** — its absence means "not fitted", not "contributed zero" — and any movement it made between the windows is in `unexplained`. Read the node as "attribution excluding X". A node whose parents are *all* constant is still `fit_failed`. See [`docs/model.md`](model.md#a-parent-that-does-not-move).

A fitted node that declares `interventions:` carries **`interventions`** (roadmap S24): one entry per intervention the fit sized, `{name, date, kind, until, learn_from, window_delta, estimate, share_of_gap, ci_95, ci_status, prob_same_direction}`. `window_delta` is the fraction of analysis-window periods the intervention was on minus the fraction of reference-window periods; `estimate` is the fitted step size times that, so a step entirely before both windows reports `estimate: 0` with `ci_95: null` and `ci_status: "indicator_unchanged"` — zero by construction, not measured, and still the thing that fixed the fit. `ci_status` is otherwise `ok`, `degenerate` when the posterior of the step size has no spread to make an interval from (the interval is withheld and the estimate stands), or `nonfinite_posterior` with the estimate withheld. The term enters `unexplained = gap − Σ contributions − trend − seasonal − Σ interventions`; it is **not** in `ranked_causes` (an intervention has no subtree to drill into) and **not** in `components`. A `learn_from: window` entry additionally carries **`claim`** — the estimate is the shift coincident with its date, whatever caused it — and the node's `fit_window` carries **`extended_for`**, the interventions whose declaration pushed this node's fit through the analysis window (an empty list otherwise). **`dropped_interventions`** lists any the fit could not size, in the `dropped_parents` shape, with a reason naming the window and where the effect went; `null` when nothing was declared or dropped. A source node that declares an intervention is fitted for it and reports `attribution_method: "posterior"` with an empty `contributions` list.

A fitted node carries **`fit_window`**: `{start, end, n_periods, n_observed, unobserved, extended_for}`. These are the periods its model trained on. They are all loaded whole periods before the analysis window, never the reference window. `n_observed` is how many of them had a value. It is less than `n_periods` when the fit ran through undefined periods (roadmap S21), and then `unobserved` is the block described under [`POST /analyze/{name}`](#post-analyzename) (`null` otherwise) and the node carries **`unobserved_warnings`**, one sentence naming the periods and whose gap they were. Quote `n_observed`, not `n_periods`, as the evidence behind the node's coefficients. `GET /metrics/{name}` carries the same `fit_window` without `extended_for`.

Grain support adds two per-node fields: `grain` (the grain the node was analyzed at) and `effective_windows` (the whole periods the requested windows snapped to at that grain). Gaps are mean-per-period at each node's own grain, so in mixed-grain trees compare nodes via `share_of_gap` and `ranked_causes` scores, not raw gaps.

### Per-node `status` — one bad node does not end the analysis

Every node in scope carries a `status`. Anything other than `"ok"` means the
node is reported without attribution while the rest of the tree comes back
normally, with the reason in `status_reason` (`null` when the status is `"ok"`).
Read `status` first and branch on it; every other key is always present, so a
skipped node has the same shape as an attributed one.

| `status` | What it means to you |
|---|---|
| `ok` | Attributed normally. |
| `window_shorter_than_grain` | Your windows hold no whole period at this node's grain, e.g. a 3-day window on a monthly node. `status_reason` names the grain and the windows. Nothing is wrong with the data; widen the window, or accept that this node can't speak to a change this short. When the **target** itself has no whole period, the request is a 422 before any fitting, because with no measured movement on the target there is nothing to attribute anywhere. The error names the grain and the most recent whole period the data holds. Through a parser-built tree that is the only way this case can arise (the target is always the coarsest node in its own scope), so on a served tree you will meet the 422, not the status. |
| `fit_failed` | The node's own model could not be fitted: its own series has no variance across the fit window, or *every* one of its parents is constant there (the reason names them), or more than half its fit window is undefined or fewer than 10 periods are observed (a few undefined periods are fitted through, roadmap S21), or the sampler itself failed (a model that would not initialize, or a chain that died in a multi-process run — `status_reason` carries the sampler's message). A single constant parent no longer causes this (#113) — it is dropped from the fit and named on the node's `dropped_parents`, and the attribution runs on the parents that varied. |
| `attribution_failed` | A formula node whose exact decomposition is not a finite number over these windows, in practice a zero denominator somewhere in the window — or, since roadmap C29, a probabilistic node whose parent series holds a non-finite value inside a window (an undefined rate period the fit never saw). The node's own `baseline`, `actual` and `gap` are read off the data where readable, and the split across parents is withheld with the reason. |
| `reference_before_fit_window` | The reference window starts before the first period this node's own model is fitted on: the node declares a `fit_start` later than the reference start (a lagged node's first fitted period is `fit_start` plus its longest lag). Its trend and seasonal terms have no fitted state there, so the split is withheld; `baseline`, `actual` and `gap` are read off the data and stand. The node is never fitted, and the rest of the tree answers. `status_reason` names the declaration and the earliest reference start that works. When the **target** is the node in question, the request is a 422 carrying the same sentence, before any fit. The default reference window never triggers this — it is floored at every node's first fitted period — so you meet it only with reference dates you chose. |
| `frame_unavailable` | The node's series and its parents' share no whole period at its grain over the loaded window (e.g. a monthly node whose daily parent covers no whole month), so nothing could be measured at all — `baseline`/`actual`/`gap` are `null`, not zero (roadmap C38; this was an unhandled 500). When the **target** itself has no aligned frame, the request is a 422 carrying the same diagnostic. |

`fit_failed` and `attribution_failed` exist because the alternative was worse.
One unfittable node used to abort the entire tree analysis and return nothing
at all. `status_reason` carries the engine's own diagnostic. For
`attribution_failed` it names the offending parent series, the window, and the
dates that are zero, so you can narrow the window past them or fix the series at
the source.

The RCA target itself is the exception. The whole response is about that
node, so a failure there is raised as a 422 carrying the same diagnostic rather
than buried in a status nobody would find useful.

### `ci_status`

`ci_status` reports the health of a node's credible intervals, independently of
`status`:

| `ci_status` | Meaning |
|---|---|
| `ok` | Intervals computed normally. |
| `degenerate_single_period` | A formula node whose windows snapped to one period. The block bootstrap would return identical replicates, so intervals are withheld rather than reported at a falsely-zero width. |
| `posterior_only_single_period` | The same for a posterior node. Coefficient uncertainty remains, but the window-sampling component is absent, so the interval is narrower than the truth. |
| `nonfinite_bootstrap_replicates` | At least one interval on this node was computed from a subset of the bootstrap replicates, or withheld because too few survived. A resampled denominator can land on ~0 even when no single period is zero. The point estimates are unaffected, because they are the exact Shapley values, never bootstrap means. Only the intervals lost resolution. |
| `degenerate_bootstrap_spread` | A parent holds the same value across a whole window (an unlaunched feature, a stock held flat), so every bootstrap replicate resamples the same number. Intervals that would be exactly zero-width are withheld — a zero-width interval is the absence of information, not certainty. |
| `nonfinite_posterior` | A posterior node whose fitted posterior holds a non-finite value in at least one term: a parent's coefficient, the trend or seasonal component, or a declared intervention. That term is withheld whole — `estimate`, `ci_95`, `share_of_gap` and `prob_same_direction` are all `null`, never a NaN and never a zero — and so are the node's `unexplained` and `unexplained_status`, because a residual computed around a missing term would publish that term's effect as unexplained. The terms that were finite keep their numbers, and a contribution with a `null` share carries no weight in `ranked_causes`. This is the only `ci_status` under which a *point estimate* is missing; re-fit the node before reading it. |

**Two-level attribution (formula nodes).** Each formula-node contribution *usually* carries a `decomposition`, `{"means": {estimate, ci_95}, "comovement": {estimate, ci_95}}` with `means + comovement = estimate` exactly per bootstrap replicate, and the node carries an `interaction` summary (the summed co-movement shift across parents, with its own CI). The UI's default **Headline** view is the classic price/volume/mix bridge built from these: one row per parent showing its means-bridge contribution, plus one explicit *co-movement shift* row, plus unexplained. The rows total to the gap. The **Detailed** toggle expands each parent to its full split. The interaction is shown as its own labeled row rather than silently folded into the factors; for products it is exactly the parents' covariance delta, for other formulas the full within-window co-movement/Jensen shift.

The exception is a `kind: rate` node whose `formula` is `num / den` over its own declared `denominator`. Its window value *is* the formula of the window aggregates (`Σnum / Σden = mean(num) / mean(den)`), so the decomposition is the window-means bridge and nothing else: `aggregation: "components"` on `GET /shapley`, and both the per-contribution `decomposition` and the node's `interaction` are absent rather than reported as zero. A term the decomposition does not contain must not be published as a term measured to be zero.

## Root cause analysis

`POST /rca/{name}` combines the two attribution methods across a metric tree:

- **Formula nodes** get `attribution_method: "shapley"`, exact symmetric per-day Shapley values (a window-means bridge plus each parent's share of the within-window co-movement term of each window, analysis added and reference subtracted), so shifts in the parents' within-window co-movement are attributed to parents. `unexplained` is only the target's own measurement noise around the formula; for an exact identity it is zero.
- **`unexplained_status`** says what that number is, because `0` means two opposite things. `"measured"` means the node has its own `source`, it was fetched, and the decomposition was compared against it; zero means it reconciled. `"definitional"` means the node is [derived](yaml-reference.md#kinds) (no `source`, so its series *is* the formula); zero means nothing was checked. `null` when no attribution ran. The UI labels the second case *unexplained — none by definition* and the exported report spells it out; never read a definitional zero as a passed identity check.
- **A node whose window value does not exist** reports `status: "undefined_over_window"` with `baseline`/`actual`/`gap` all `null` when every period of one of its windows was undefined (a rate whose denominator is zero has no rate). A window merely *containing* undefined periods is fine, because rates aggregate as `Σnumerator / Σdenominator`, so those periods drop out of both sums.
- **A rate's `baseline`/`actual`** are `Σnumerator / Σdenominator` over the window whenever the metric declares a [`denominator`](yaml-reference.md#kinds), not the average of its per-period ratios. A rate that declares none falls back to that average over its defined periods, and the startup log names every such node.
- **`window_aggregate`** says which of those two you are looking at, on every `kind: rate` node (`null` on a flow or a stock, which have one aggregation and it is not in question). `"components"` is the real `Σnumerator / Σdenominator`. The `period_mean_*` values are all the same arithmetic, the mean of the defined per-period ratios, and differ in *why*, which is the part that changes what you should do: `"period_mean_none_exists"` (the metric declares [`no_denominator`](yaml-reference.md#grains), so no pair of series makes this quantity, e.g. a median; this is the only number there is and nothing is missing), `"period_mean_undeclared"` (nobody has said what the rate is a rate of; declaring one gets you the real aggregate), `"period_mean_weights_unavailable"` (declared, but its series does not cover these windows). `window_aggregate_reason` carries the author's own words for the first and an explanation for the others; it is `null` for `"components"`.
- **Probabilistic nodes** get `attribution_method: "posterior"`. Each contribution is the posterior over the parent's raw-scale coefficient (`beta_raw`) times the parent's window-over-window change. Lagged parents are compared over windows shifted back by the lag, and each lagged contribution reports `lag` and `parent_windows`, the parent's own shifted `{reference, analysis}` windows, so you can see (and reuse, e.g. for `POST /rca/{parent}/slices`) exactly which parent periods were examined. These nodes also report a `components` block: the fitted model's own trend and seasonal terms as window-over-window deltas with CIs, so they no longer hide inside `unexplained`. `components` carries only the terms the model actually contains. Every fit has a local level, so `trend` is always there, but a node that declares no [`seasonality`](yaml-reference.md#seasonality) has no `seasonal` key at all rather than a 0.0 with a zero-width interval.

- **Accumulating stocks** (a `kind: stock` that declares [`accumulates`](yaml-reference.md#accumulation-stocks-that-change-only-through-their-flows), roadmap S26) get `attribution_method: "accumulation"`. The stock's identity is replayed from its level just before the reference window. `components` carries one key, **`momentum`** (`{estimate, ci_95}`): the replay with every path held at its reference-window value, nobody's fault and never ranked. Each **contribution** is a path, an exact Shapley value over replays with that path at its actual value, and carries **`path`**: `"inflow"`, `"outflow"` (Form F) or `"exit_rate"` (Form R). `momentum + Σ contributions` is `accumulation.replayed_gap`, and `unexplained = gap − replayed_gap`: `"measured"` in Form F and in Form R with declared outflows, `0` and `"definitional"` when the exit rate is implied from the stock. Intervals resample the reference window's periods (the baseline is where the uncertainty is); a one-period reference withholds them with `ci_status: "degenerate_single_period"`. The node also carries **`accumulation`** (`null` on every other node): `{form: "flows" | "rate", inflows, outflows, exit_rate, exit_rate_source: "outflows" | "implied" | null, opening: {period, level}, replayed_gap, baselines: {path: reference value}, equilibrium}`. `equilibrium` is `null` in Form F; in Form R it is `{reference, analysis}`, each `{level, exit_rate, e_folding_periods}`: the Little's-law steady state `Σ inflow / h` the stock was relaxing toward in that window, and how many periods it takes to close `1 − 1/e` of the distance (`null` fields where the exit rate is not a positive proportion). If the stock has no value in the period before the reference window, or a path has none inside the span (an exit rate where the stock opened empty), the node reports `attribution_failed` naming the periods; on the target, the request is a 422. In `ranked_causes` an accumulating stock is scored on what its paths leave to it (its score times `1 − Σ` its paths' hop weights), so the exit rate or inflow that moved it can outrank it.

Every contribution is reported as an `estimate` (mean), a 95% interval (`ci_95`), and `prob_same_direction` (mass on the dominant side of zero). The intervals combine coefficient uncertainty (probabilistic nodes) with window-sampling uncertainty: the window means themselves are resampled with a circular moving-block bootstrap (≤7-day blocks, jointly across metrics, seeded so responses are deterministic). This is what keeps a 3-day analysis window honest. Its CIs are visibly wider than a 4-week window's.

`prob_same_direction` is a proportion over those 500 replicates, so it is never published as 1.0. There is no representable value between 0.998 and 1, and a saturated count is the estimator running out of resolution, not a measurement of certainty. A saturated estimate publishes the ceiling alongside `prob_same_direction_censored: true`, and the UI and the exported report both render it as the bound it is: `>99.8%`. `prob_concentrated` (slices) and `prob_direction` (what-if) follow the same rule with their own sample sizes. Read it as "no replicate crossed zero", not as "the sign is certain".

Unfitted probabilistic nodes in scope are fitted on demand, on data strictly before the analysis window, and cached, so the endpoint works without a prior `/analyze` call — with the same `inference_method` parameter, the same NUTS default and the same reuse rule described above.

`ranked_causes` is a documented heuristic. It propagates an influence score from the target up the ancestor tree, weighting each hop by the parent's `|share_of_gap|` (capped at 1) divided by the child's total gross parent movement, meaning the sum of every parent's `|share_of_gap|`, floored at 1 so a decomposition that sums tidily is never penalized. That divisor is what stops a parent scoring full marks on a gap its siblings cancelled: two parents at +165% and −62% both rank *below* a lone parent cleanly explaining 80%. Each row carries `via`, the child it was reached through, so a score can be traced back to the hop that produced it. A node no hop ever reached is omitted rather than listed at zero; `nodes` remains the full inventory of what was in scope. Use it as a triage ordering, not as a probability.

`reference_sensitivity` says whether that answer survives moving the reference window (roadmap S23). Every number above is a contrast of two window means, and `ci_95` resamples periods *inside* the windows only; the reference block itself — usually the engine's own choice, per `reference_defaulted` — is not sampling error, so it is checked separately. The engine re-runs the attribution under two neighbouring blocks, one period earlier (a week, or a month on a month-grain scope) and one whole block earlier, each clamped to the loaded history and reported. Both move the block by **whole periods of the scope's coarsest grain** — an April reference one month earlier is March 1 to 31, and a three-month block one block earlier is the three months before it — and two shifts that land on the same whole periods (a one-month reference, where both are the previous month) are reported once. The alternatives attribute over the fits the published run itself used and never fit: a node the published run could not fit is `fit_failed` under every alternative too, for the same reason.

```json
"reference_sensitivity": {
  "status": "stable",
  "top_cause": "order_count",
  "top_cause_stable": true,
  "gap_sign_stable": true,
  "compared": ["top_cause", "gap_sign"],
  "gap_range": [-8400.0, -7900.0],
  "reason": null,
  "alternatives": [
    {"shift": "one_period_earlier", "label": "one week earlier",
     "reference_window": {"start": "2023-12-25", "end": "2024-02-08"},
     "status": "ok", "reason": null, "gap": -8400.0, "top_cause": "order_count", "note": null},
    {"shift": "one_block_earlier", "label": "one whole block earlier",
     "reference_window": null, "status": "unavailable",
     "reason": "no loaded history before 2024-01-01 for a block one whole block earlier; …",
     "gap": null, "top_cause": null, "note": null}
  ]
}
```

`status` is `stable` when every alternative that could answer names the same first-ranked cause and the same gap direction as the published windows, `unstable` when any differs (`top_cause_stable` / `gap_sign_stable` say which), and `unavailable` when none could answer — `reason` says why, and *unchecked is not stable*. `compared` lists what the verdict is about, and is the field to build a sentence from: `["top_cause", "gap_sign"]` normally, `["gap_sign"]` when the published run ranked no cause at all (a source target, a negligible gap) — `top_cause` and `top_cause_stable` are then both `null`, meaning *there was no top cause to compare*, and a `stable` says the gap's direction survived and nothing about a cause — and `[]` when the status is `unavailable`. `gap_range` spans the target's gap under the published block and every answered alternative; it is a sensitivity band, not an interval, and is never folded into `ci_95`. Each alternative's own `status` is `ok` (it answered), `unavailable` (no readable history for the block, or the engine refused it) or `gap_unavailable` (it ran, and the target has no finite gap under it). An alternative the engine refused (coverage, an undefined target over that block, no whole period, a reference before the target's own `fit_start`) carries the refusal in `reason` with `gap: null`; a block shortened to fit the loaded history says so in `note`. The check runs whether or not the reference was defaulted; pass `reference_sensitivity=False` to `run_rca` in library use to skip it.

See [model.md](model.md) for how to read `components`, `unexplained`, and the bootstrap's assumptions.

## `GET /progress/{run_id}`

RCA and simulation can spend a minute or more fitting ancestor models on a wide tree. Pass any
opaque `run_id` you like to `POST /rca/{name}` or `POST /simulate` and poll this
endpoint while the request is in flight to see what the engine is doing:

```bash
curl -X POST "http://localhost:9090/rca/revenue?analysis_start=2024-04-03&analysis_end=2024-04-09&run_id=abc123" &
curl -s "http://localhost:9090/progress/abc123"
# {"stage":"fitting","metric":"order_count","current":1,"total":3}
```

Stages are `waiting` (queued behind another analysis), `resolving`, `fitting`
(with `metric`, `current`, `total`), then `attributing` or `simulating`. An
unknown or finished id returns `{"stage": null}` with a 200. To a poller a
finished run and a never-started one are the same answer.

Progress is optional. Omit `run_id` and nothing is tracked, which is the
default for every non-UI caller. It never affects the analysis or its result.

## `POST /rca/{name}/slices`

The traverse-then-slice follow-up: attribute one metric's window-over-window gap across a declared dimension's values. The reference dates are optional here too (same defaulting rule; the response carries `reference_defaulted`). When slicing a lagged parent surfaced by an RCA, though, pass its `parent_windows` explicitly, because the default matches the metric's own timeline, not a lag-shifted one.

```bash
curl -X POST "http://localhost:9090/rca/signups/slices?dimension=region&reference_start=2024-02-05&reference_end=2024-03-03&analysis_start=2024-03-04&analysis_end=2024-03-10"
```

```json
{
  "metric": "signups", "dimension": "region", "grain": "day", "kind": "flow",
  "effective_windows": {
    "reference": {"start": "2024-02-05", "end": "2024-03-03", "n_periods": 28},
    "analysis": {"start": "2024-03-04", "end": "2024-03-10", "n_periods": 7}
  },
  "baseline": 1240.0, "actual": 1130.0, "gap": -110.0,
  "attribution_method": "slice_sum",
  "slices": [
    {"value": "emea", "baseline": 273.0, "actual": 178.0,
     "contribution": -95.0, "share_of_gap": 0.86, "baseline_share": 0.22,
     "excess": -70.8, "ci_95": [-84.1, -57.9], "prob_concentrated": 0.99,
     "noise_level": false},
    {"value": "__other__", "n_values": 2, "contribution": -9.0, "...": "..."}
  ],
  "reconciliation": {"mean_residual": 0.0, "max_abs_residual": 0.0,
                     "residual_share_of_baseline": 0.0, "status": "ok"},
  "localization": "localized", "localized": true, "localization_threshold": 0.25,
  "ci_status": "ok", "caveats": [],
  "rollup": {"where": "sql", "n_distinct": 41, "n_folded": 33}
}
```

- `contribution` is the slice's own window-mean change; contributions sum exactly to the sliced gap (flows/stocks are sum identities over slices).
- `excess = contribution − baseline_share × gap` is the localization signal: how much more of the gap the slice carries than its size predicts. Excesses sum to zero, because concentration is a reallocation of the gap. `prob_concentrated` is the bootstrap probability the excess direction is real; `noise_level: true` rows should not be narrated as localized.
- `ci_status` here takes `ok`, `degenerate_single_period` (single-period windows: nothing to resample), or `degenerate_bootstrap_spread` (a slice constant within each window collapses its replicates). Under either degenerate value the affected `ci_95`, `prob_concentrated` and `noise_level` are `null` — withheld, not zero-width — and the `localized` verdict is withheld with them, because a `noise_level` the engine declined to measure is not evidence the leader is above noise.
- Rate metrics return `attribution_method: "slice_blend"`: each slice splits into `within` (its own rate moved) and `mix` (traffic shifted between slices), summing exactly to the blended gap, with the total composition effect in `mix_total`: `{estimate, ci_95, ci_status}`. `estimate` is the exact sum of the rows' `mix`; `ci_95` is a bootstrap interval, or `null` when it was withheld, and `ci_status` says why in the tree's vocabulary (`ok`, `degenerate_single_period`, `degenerate_bootstrap_spread`, or `nonfinite_bootstrap_replicates` when some replicates resampled a window with no weight and were left out).
- `reconciliation` compares the slices' sum (or weighted blend) against the metric's own series. `"discrepant"` means the dimension doesn't cleanly partition the metric; attributions are then approximate, and say so.
- **`localization`** is the headline verdict, in three states, and the UI, MCP and the test suite all read this one field rather than re-deriving the rule:
  - `"localized"` — the leading slice's excess reaches `localization_threshold` of the gap with its evidence intact (not `noise_level`, shares not withheld) **and** it is a real value of the dimension. The UI's "*X carries N% of the gap*" line renders exactly this state.
  - `"not_localized"` — no slice carries enough of the gap beyond its own size. Narrate the gap as spread across slices rather than naming the top slice, which exists only because ranking always produces a first row.
  - `"long_tail"` — the leader clears the threshold but *is* `__other__`, the roll-up of the values outside `top_k`. The tail genuinely moved, so this is not "not localized"; but `__other__` is the set of values nobody enumerated, so it is not a segment to go and act on either. Say the gap is concentrated in the long tail, and hand back **`localization_remedy`** — one sentence naming what to change to see inside the roll-up (raise this dimension's `top_k`, pin `values:`, or slice another dimension), present only in this state and `null` otherwise. Never narrate it as "`__other__` is the cause".
- **`localized`** (boolean) is the same verdict in its older two-state form, kept for consumers written against it: it answers only *may I print "X carries N% of the gap"?*, so it is `true` exactly when `localization == "localized"` and `false` under both other states. A reader that knows only the boolean therefore stays restrained instead of naming the roll-up.
- **`additivity`** (`"exact"` | `"overlapping"` | `"unknown"`) comes from the binding, never from the residual. `"overlapping"` means an entity may hold several values of this dimension inside a period, so the slices overstate the metric by the amount in `overlap`. That is arithmetic, not a defect. Per-slice `share_of_gap` is then `null` (they would be shares of a total the slices don't sum to), and `reconciliation.status` is `"not_applicable"` rather than `"discrepant"`, which keeps `discrepant` meaning *unexplained* divergence.
- **`entity_flows`** (when the provider can classify entities; otherwise `null`) sits beside the attribution, never inside it: `totals` of new / churned / retained / migrated entities across the two windows, the top `migrations` with `migrations_total`/`migrations_truncated`, and `reconciles_to_gap: false`, because window-level sets do not reconcile to a window-mean gap. A migration nets to zero across slices; naive slicing reads the same event as two large offsetting causes.
- When slicing a lagged parent surfaced by an RCA, pass the parent's lag-shifted windows. Its RCA contribution carries them as `parent_windows`; those are the periods that influenced the child.

Sliced series are fetched from the provider on demand for just these windows and cached per (metric, dimension, window, selection); nothing about slicing touches the startup data or the fits.

- **`rollup`** says which side folded the values outside `top_k` (or the `values:` pin-list) into `__other__`. `{"where": "sql", "n_distinct", "n_folded"}` means the provider's query returned only the kept slices plus one `__other__` row per period, ranked over exactly the two windows above, so the frame that crossed the wire was bounded by `top_k` rather than by the dimension's cardinality (the `dbt` provider, for flows and for rates whose `weight` is provably the ratio's denominator). `{"where": "client", "reason": …}` means the frame was fetched whole and the engine folded it — the reason names why (the provider cannot fold, a stock's forward fill, a whole-frame snapshot served from disk, `BREAKDOWN_SLICE_ROLLUP=client`). The numbers are the same either way, to float tolerance; the difference is what the process held in memory to get them. The 100-distinct-value cap applies to `n_distinct`, so a dimension too wide to localize is refused off a frame of a few hundred rows instead of after materializing it.

**Both windows must lie inside the loaded data window.** Because slicing reads
from the provider for whatever window you ask for, an out-of-range request is a
422 naming the loaded window, checked before any provider call. Previously
nothing bounded these dates beyond "they parse", so a typo could ask a
warehouse for a 200-year scan, hold the tree's lock for the duration, and only
then fail for having no data in it. If you need a window outside what is
loaded, restart with a wider `--start-date`/`--end-date` for that tree.

**A sliced query the source refuses is a 422 that names the dimension.** A
binding dimension whose `column:` is not on the relation, or a dimension shape
the provider cannot compile, fails in the source's own driver; the response
says which metric and dimension were being sliced and the error's class, and
points at `breakdown doctor`, which runs one sliced query per declared
dimension. The driver's message quotes the generated SQL, so it is appended
(`Cause: …`) only when no `BREAKDOWN_API_TOKEN` is configured or the request
presents it — the same condition as `sql`/`bind` on `GET /dag`. Any other
refusal from the slice engine is a 422 with its reason, as on `/rca`.

## `POST /simulate`

Do-operator what-if: intervene on one or more metrics, propagate the change
through the downstream subgraph per posterior draw, and report the steady-state
effect with credible intervals. The scenario is a JSON body; the query
parameters are `inference_method` (`nuts` | `advi`, default `nuts` — the
sampler for any node this scenario has to fit, with the same meaning and the
same reuse rule as on [`POST /rca/{name}`](#post-rcaname)) and the optional
`run_id`.

| Body field | Type | Description |
|---|---|---|
| `baseline_start` | date | Start of the window defining "current normal". Required on a tree with data; rejected on a [cold-start tree](yaml-reference.md#cold-start-mode-what-if-with-no-data), where operating points come from each node's declared `baseline` instead |
| `baseline_end` | date | End of that window. Same rule |
| `interventions` | list | `{metric, mode, value}`. `mode` is `set` (absolute level), `delta` (absolute change), or `pct` (fractional change, `0.1` = +10%). One intervention per metric |
| `assumptions` | list | `{source, target, effect: {kind, low, high}, id?, note?}`. A user-asserted effect on an edge the tree doesn't encode. `kind` is `relative` (scaled by the target's baseline) or `absolute` (the target's business units); `low`/`high` are read as the central 90% interval of a Normal |
| `levers` | list | `{name, value?, unit?}`. Display metadata only; levers have no dynamics of their own in v1 |

A scenario needs at least one intervention or assumption, and at most 10 of
the two combined. The source decomposition enumerates coalitions exactly as
[formula attribution](yaml-reference.md#formula) does, and is capped for the same reason.

`baseline_start`/`baseline_end` are the window the simulation measures *from*:
each node's operating point is its mean over that window, at the node's own
grain. It is not a fit window. Coefficients come from posteriors fitted on all
loaded history, or from declared priors on a cold-start tree.

```bash
curl -X POST "http://localhost:9090/simulate" \
  -H 'Content-Type: application/json' \
  -d '{
    "baseline_start": "2024-03-13",
    "baseline_end": "2024-04-09",
    "interventions": [{"metric": "daily_sessions", "mode": "pct", "value": 0.10}]
  }'
```

Analysis routes (`/rca`, `/simulate`, `/analyze`, `/shapley`, slicing) can
also answer **409**: a previous run on this tree was cancelled mid-flight
(engine threads cannot be), and its orphan is still finishing — retry once it
completes (roadmap C41). The MCP tools take the same guard, so a tool call
abandoned by its client is refused for the next caller on either surface, and
an MCP caller gets the same sentence as a tool error.

Every analysis route answers a refusal with **422** and the reason in
`detail`: a window the data does not cover, a grain with no whole period, a
node with too little history, a sampler that failed. Anything else is a 500.
The MCP tools carry the same text for the same refusals.

And a metric **outside the scenario's affected cone**
whose baseline window holds no whole period at its grain (or no defined value)
is omitted from `nodes` and named in `warnings` as
`{"kind": "baseline_unavailable", "metric": …, "detail": …}` rather than
blocking the whole scenario (roadmap C39) — a disconnected monthly metric no
longer makes every sub-month what-if unusable. A metric the scenario actually
propagates through still refuses loudly, unchanged.

One more refusal of the same kind (#113): a scenario that routes a change
through the edge of a parent the fit **dropped** — constant over the fit
window, so no coefficient exists for it — is a 422 naming the parent and the
nodes that would have been simulated with that link missing. A dropped parent
the scenario never touches does not block it.

The response carries `mode` (`fitted` | `cold_start`), the resolved
`baseline_window` (null in cold start), `n_draws`, `seed`, a `sources`
decomposition (each intervention's and assumption's signed share, summing
exactly to the point delta by Shapley efficiency), per-node results
(`status`, one of `baseline` | `affected` | `intervened`, plus `baseline`,
`simulated`, `delta` with `ci_95`, `relative_delta`, `prob_direction`,
`fit_quality`, `khat_status`, `khat_borderline`, `khat_warnings` — the last
three null on the NUTS default — `collinearity_status`,
`collinearity_warnings` (the S4 verdict on the fit behind this node's slope;
null where the node has fewer than two parents), `ppc_status`, `ppc_warnings`
(the S3 verdict on whether that fit's model reproduces its own history; a
`severe` node's scenario magnitude rests on a model the data argues against),
`extrapolation`,
`non_physical`, `contributions`), plus
`warnings` and always-on `caveats`. The run is seeded, so identical calls are
byte-identical.

The two honesty flags are different claims and both travel per node, with the
sentence for each in `warnings`. **`extrapolation`** is empirical: the value is
outside the loaded history (or, in cold start, outside the declared `plausible`
band). **`non_physical`** says the value cannot exist — either the tree
declares a bound it breaks ([`share: true`](yaml-reference.md#grains)
on a `kind: rate` node bounds it to `[0, 1]`, in both directions and with or
without history), or the metric has never been negative and this scenario made
it so. A node can carry both; a node carrying only `non_physical` is one whose
number should not be quoted at all.

An **accumulating stock** in Form R ([`accumulates`](yaml-reference.md#accumulation-stocks-that-change-only-through-their-flows),
roadmap S26) settles at its Little's-law steady state, `Σ inflow / exit rate`,
so its `delta` is equilibrium to equilibrium. An affected one that the scenario
did not pin carries **`steady_state`**: `{grain, baseline, simulated}`, each
`{level, exit_rate, e_folding_periods, periods_to_95pct}`, and `warnings` gains a
`time_to_equilibrium` entry saying how long the stock takes to get there. The
observed baseline beside it need not be an equilibrium. A scenario that moves
a flow of a **Form F** stock is refused with a 422: such a stock has no steady
state, since a sustained change in its net flow adds the same amount every
period without limit. Pinning the stock itself is allowed.

On a fitted tree, every `kind: rate` node also carries `window_aggregate` and
`window_aggregate_reason`, the same labels an RCA response puts beside a
rate's `baseline`/`actual` ([above](#root-cause-analysis)),
because the baseline here is the same window arithmetic and a `period_mean_*`
fallback should be read the same way wherever it appears. A scenario whose
arithmetic produces a non-finite number anywhere (a zero denominator inside a
formula over the baseline window) is refused with a 422 naming the nodes
rather than encoded. There is no partial result worth keeping, because deltas
propagate. On a cold-start tree the same policy fires one step earlier. A
formula that divides by a belief whose draws cross zero is refused with the
divisor and the remedies named (a `plausible` floor above zero, or a
`LogNormal` baseline), because the ratio's Monte-Carlo mean would not exist
and its centre would be an artifact of the seed.

Pass an optional `run_id` query parameter to follow a long simulation with
[`GET /progress/{run_id}`](#get-progressrun_id), exactly as for
RCA.
