# Changelog

Notable changes to **breakdown**, distributed as `metric-breakdown`.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**Pre-1.0 contract.** While the major version is `0`, the public API is the CLI,
the tree YAML schema, and the HTTP/MCP surface — and breaking changes to any of
them land in a **minor** bump (`0.1 → 0.2`), with patch releases reserved for
fixes. Callers who need stability should pin the minor series they tested
against (e.g. `metric-breakdown~=0.1.0`) until 1.0.

**Breaking changes for tree authors** get their own list at the top of a
release's notes: every rule that makes a tree which loaded on the previous
release stop loading, in one place, whatever section explains the why. A
change to the HTTP or MCP shape is called out where it lands; a change to
what the YAML accepts is what a person restarting a production serve most
needs to see first. (Convention added 2026-09-14 after a field report, #117,
found the slice-weight grain rule under a heading that did not read as "your
YAML may stop loading" — and, on checking, that the rule shipped in 0.1.0 and
its notes never listed it at all.)

## [Unreleased]

### Added

- **Stocks that accumulate their flows** (roadmap S26). A `kind: stock` may
  declare `accumulates:`, either `{inflows, outflows}` (Form F: the stock gains
  its inflows and loses its outflows) or `{inflows, exit_rate}` (Form R: what
  leaves is a share of what is there). In Form R the engine derives the exit
  rate, from declared `outflows` when you give them or implied from the stock
  otherwise, and adds it to the tree as its own node. The identity is checked
  at load with the worst periods named. RCA replays it: the stock's gap splits
  into **momentum** (what it would have done with its flows unchanged, a
  component like trend) and an exact Shapley value per flow or exit rate, and
  the stock is ranked on what its flows leave to it, so a stall ranks the exit
  rate above the stock it drains. What-if moves a Form R stock to its
  Little's-law steady state and says how long it takes to get there, and
  refuses a scenario through a Form F stock, which has none. New payload
  fields: `accumulation`, `components.momentum` and `contributions[].path` on
  an RCA node (`attribution_method: "accumulation"`); `steady_state` and a
  `time_to_equilibrium` warning on a what-if node; `accumulates` and
  `exit_rate_of` in definitions (`/dag`, MCP `get_tree`, `explain_metric`).
  Additive: a tree that does not declare `accumulates` loads and answers
  exactly as before. See `docs/model.md`, "Accumulating stocks", for which
  form to choose.

- **A trend with a slope, per node** (roadmap S8). `trend: {kind:
  local_linear}` (with an optional `slope_sigma`) gives a metric that grows
  on its own a forecast that keeps growing, instead of its last level. Opt-in:
  measured, it removes the bias on a growing stock and is wrong on rates, so
  the local level stays the default. A fit with a slope takes two to three
  times as long.
- **A per-node observation model** (roadmap S20, first half). `likelihood:
  negative_binomial` for counts, or `mean_scaled_gaussian` for noise that
  grows with the level; `gaussian` stays the default and an undeclared node
  fits exactly as before. Refused on formula nodes, on `negative_binomial`
  for a rate or a series outside its support, and on `mean_scaled_gaussian`
  for a series that is zero in half or more of its periods. A declared
  likelihood keeps the explicit latent level, so it fits several times slower.

### Changed

- **A node with undefined periods is fitted through them instead of
  refused** (roadmap S21). A rate whose denominator is zero in some weeks
  used to report `fit_failed` and lose its whole posterior. Now the period
  is a missing observation: nothing is imputed, no row is dropped, the
  model carries its level through and its intervals widen there. A child
  whose parent is undefined at a period skips that period too. The floor of
  10 periods now counts *observed* periods. A fit more than half undefined
  is still refused, with a coarser grain as the remedy. An infinite value is
  refused by name rather than treated as undefined.
- **Every fit says how many periods it observed.** `diagnostics` gains
  `n_periods` and `n_observed`, and `unobserved` / `unobserved_warnings`
  when any period was skipped. Every `fit_window` (RCA nodes,
  `GET /metrics/{name}`, MCP `explain_metric`) gains `n_observed` and
  `unobserved`, RCA nodes gain `unobserved_warnings`, and MCP's
  `compact_rca` gains `fit_observed_periods` when it differs from
  `fit_periods`. The `/metrics/{name}/ppc` band gains `n_observed` and
  `unobserved`, and is `null` at each unobserved period. Additive: no field
  changed meaning. `fit_quality` is unaffected.

## [0.3.1] — 2026-11-19

A **patch** release for one correctness defect (roadmap C65). Nothing in the
CLI, the tree YAML or the HTTP and MCP surfaces changes. If you run breakdown
from a Docker image or a locked checkout, read the first entry: results from
0.3.0 may need re-running.

### Fixed

- **A fit could silently return another fit's posterior** (roadmap C65).
  PyTensor 2.38.2, which 0.3.0's lockfile and Docker images pinned, cached
  numba-compiled functions on disk under names that were only unique within
  the process that wrote them. A process that loaded two entries written by
  different processes ran the first one's code for the second. On 0.3.0, with
  a cache kept between restarts: fit node A in one process, node B in
  another, both in a third, and B came back with A's posterior exactly,
  converged, with no error. Where the two models differed in shape the fit
  failed with an `IndexError` or a non-finite posterior instead. It needed
  two writers to agree on a detail that depends on Python's hash seed, about
  1 pair of processes in 80, or every pair under a fixed `PYTHONHASHSEED`.
  The posterior predictive check went `severe` on every case reproduced;
  R-hat and divergences did not move.

  breakdown now requires `pytensor>=2.38.3`, which no longer writes such
  entries, and keeps its compile cache in its own directory
  (`<base_compiledir>/numba-unique-ids`), because 2.38.3 still reads the
  ones an older version left behind. **If you ran 0.3.0 or earlier from a
  Docker image or a `uv sync` checkout with a `~/.pytensor` (or a mounted
  cache volume) that outlived a restart, re-run any analysis you rely on.**
  The old `~/.pytensor/numba` directory is no longer read and can be
  deleted. See [deploying.md](docs/deploying.md#the-compile-cache).

### Changed

- `pytensor>=2.38.3` is now a direct dependency. It was already installed
  through PyMC; this only raises the minimum.
- breakdown appends `numba__cache=False` to `PYTENSOR_FLAGS` in its own
  process environment when the first fit starts, so that Python processes
  started from it that do not load breakdown never touch PyTensor's shared
  cache directory. Flags you set are kept, and setting `numba__cache=False`
  yourself turns breakdown's cache off too.

## [0.3.0] — 2026-10-12

This cycle's statistical work is reference-window sensitivity (S23), declared
step and pulse interventions (S24) and a Kalman-marginalized local level
(S25), which took the demo's slowest cold RCA from 47.0 s to 19.1 s. It also
adds the `duckdb` provider over a folder of CSV / Parquet exports, per-metric windows,
`sparse: true`, and a background warm of each metric's default analysis.

A fourth adversarial review ran against this cycle's tip, scoped to what
changed since 0.2.0; every High and Medium finding was verified and fixed here
(roadmap C45–C64). This is a **minor** bump under the pre-1.0 contract:
several fixes refuse a tree or a request that loaded before, listed first.

### Breaking changes for tree authors

- **`duckdb`: an ambiguous CSV date column needs `bind.date_format` (C46).**
  A time column whose values read as day-first or month-first alike (no field
  above 12, or a two-digit year) is refused at load, with the file, the
  column, a sample value and the YAML line to add. ISO dates and Parquet
  date columns are unaffected. A declared format refuses any row that does
  not match it.
- **A load in which every fetched metric returns no rows is refused (C47).**
  `NoDataInWindow`, with the remedy: pass `--start-date` / `--end-date`
  covering the data. It used to serve zeros with `/health: ok`.
- **`duckdb` reads only inside `data_dir` (C60).** A `relation` or `bind.sql`
  that reads an absolute path, a `../` path, `https://` or `s3://` is refused
  (`OutsideDataDir`). Set `provider.allow_external_access: true` to opt out;
  a warning is logged when it is on.
- **A dimension holding a real value named `__other__` or `__null__` is
  refused on slice requests (C62),** in both roll-up modes, with the same
  message. The tree still loads.
- **`duckdb` timestamps with an offset now bucket by UTC date (C48).** This
  changes numbers, not loading: a tree served under a non-UTC `TZ` with
  tz-aware columns will see different daily totals.
- **A formula node whose identity holds to float rounding is refused as
  zero-variance on `/analyze` and what-if fits (C45).** It used to be fitted
  to the rounding residue unless the residue was exactly 0.0.

### Security

- **`GET /metrics/{name}` redacts `sql` and `bind` on the same terms as
  `GET /dag` (C51).** With `BREAKDOWN_API_TOKEN` set and not presented, both
  come back `null`. One serializer now handles every `MetricDefinition`.
- **A tree's raw load, parse or discovery error is withheld from callers who
  do not present the token (C51).** Data-route 503s, `GET /trees` and
  `POST /trees/{id}/load` carry the classification (`load_error_kind`:
  `parse_error` or `data_load_error`) and a sentence; the raw text, which can
  quote generated SQL and server paths, is in the log. With no token
  configured, nothing changes.
- **`GET /health` withholds metric names on the same terms (C51).**
  `data_through_bounded_by`, `short_series`, `sparse_fills` and the new
  `no_nonzero_data` are `null`, with counts under `withheld`. `status` and
  `data_through` are never withheld.
- **MCP analysis tools run inside the per-tree engine guard (C52).** A call
  that arrives while an abandoned analysis is still finishing is refused with
  a retryable message, where it used to start a second sampler beside it.

### Added

- **`--warm latest` / `BREAKDOWN_WARM=latest`: the default analysis is fitted
  before anyone asks (roadmap 3.10, step 1).** After a tree loads, a
  background task fits everything each metric's default analysis needs — the
  window the UI selects when that metric is opened — so the first Analyze
  click is a cache hit. The tree lock is taken per fit, so a person's request
  mid-warm waits for at most one fit; warm fits enter the trace cache as its
  oldest entries, so a warm never evicts a fit somebody asked for (it stops
  and logs when the budget has no room). Off by default. Progress is on
  `GET /meta` under `warm`.
- **The CSV / Parquet on-ramp — `provider: duckdb` (roadmap 2.2, #138).** A
  folder of exports is enough to run an RCA: `provider: {type: duckdb,
  data_dir: ./exports}` makes every `.csv` / `.parquet` directly inside the
  folder a relation named by its stem, read in-process by DuckDB, and each
  fetched node declares the same `bind:` block it would declare over a
  warehouse table under `dbt` — so the grain claim `doctor` asserts, declared
  `dimensions` slicing and `agg: ratio` decomposition all hold on day one, and
  the tree moves to a warehouse later by changing `provider:`. No new fetcher
  class: it is the `dbt` provider's `DbtDataFetcher` with the tree's own
  bindings and a connection over the files. A top-level `sql` is refused
  under `duckdb` with the pointer at `bind.sql` (they are different
  contracts), an unbound node is refused at parse, a relative `data_dir`
  resolves against the tree file, and a missing folder, an empty one or a
  stem collision is refused by name. The provider is never wrapped in the
  snapshot cache — the files are the artifact, and a snapshot keyed without a
  content hash would freeze an edited CSV silently. `breakdown doctor` walks
  `data files` and then the binding checks the `dbt` provider runs, now
  extracted into one shared function; that shared chain gained a final
  `metric sql runs` step for both providers, which fetches every metric over
  the probe window (the grain claim never selects the `measure` column, so a
  misspelt one used to survive to the first `serve`). New extra:
  `pip install 'metric-breakdown[duckdb]'`, included in `[all]`. Original
  implementation by @justincfung, reworked from a `date, value` SQL provider
  to the `bind:` route.
- **Known, dated interventions — `interventions:` and `fit_start` on a
  node (roadmap S24, #114).** A metric whose history is made of steps —
  price flips, on-sale days — can declare them: each `{name, date, kind:
  step | pulse, until?, prior?, learn_from?}` becomes a known 0/1 regressor
  the fit sizes on its own `beta_intervention_raw` axis (never appended to
  `beta`, whose order is the parent list), with the prior in the metric's
  own units. The author dates the step; the engine sizes it — automatic
  changepoint detection stays out. An intervention with no instance inside
  the fit window is dropped by name (`dropped_interventions`, the #113
  shape), never silently. On an RCA node each fitted intervention is its own
  term — `estimate`, `ci_95`, `ci_status`, `prob_same_direction`,
  `window_delta` — entering `unexplained = gap − Σ contributions − trend −
  seasonal − Σ interventions`, outside `ranked_causes` and outside
  `components`; the posterior predictive check runs conditioned on the
  declared steps and says so (`ppc.conditioned_on_interventions`).
  `learn_from: window` is the per-intervention opt-in that lets the node's
  RCA fit see the event's own periods (Box–Tiao intervention analysis), with
  the claim stated on the entry and `fit_window.extended_for` on the node.
  `fit_start` cuts one node's fit to whole periods on or after a date, the
  per-node form of `--start-date`. On `GET /metrics/{name}`,
  `POST /analyze/{name}`, `POST /rca/{name}`, `explain_metric`, `run_rca` and
  `get_tree`; the UI gives each a labelled row in the coefficient and
  contributions tables and draws the dates on the PPC panel. Refused on a
  formula node and under `provider: none`. Measured on a synthetic world: an
  undeclared step of about two series SD widened β's interval 2.5× and
  pulled its mean off the truth, and with a co-stepping parent put β at 0.94 against a truth
  of 0.5; declared, β returned to 0.55 [0.48, 0.60] and the step to 28.6
  [26.8, 30.5] against 30.
- **Per-metric windows: a short series bounds only the analyses that read
  it** (#112, #135). The within-grain join is outer, each metric keeps its
  own range, and a fit's window is the intersection of the node's range and
  its parents' — so a frozen feed no longer clips its siblings' history, an
  RCA on a target that does not read it runs (byte-identical to the same
  tree with the feed intact), and one that does is refused naming the series
  that stops short and where it runs. The load-time record is `short_series`
  ("these metrics stop at X") on `/meta`, `/health` and `get_tree`, replacing
  the unreleased `grain_clipping` ("the grain was cut to X"); `/health` adds
  `data_through_bounded_by`, `/meta` adds `data_from`, `GET /metrics/{name}`
  adds `fit_window`. Also: `ranked_causes` ties now break on the name rather
  than on set order, which swapped equal-score siblings between processes.
- **`sparse: true` — an absent period on an event-count flow is a zero, by
  declaration** (#112, #133). A `kind: flow` metric whose source emits rows
  only on event days no longer ends at its last event: with the flag, every
  period with no row inside the loaded window — either edge included — is
  filled with `0` by the tree's own statement, since a declaration about the
  source cannot be believed at one edge and not the other. Refused on a
  stock, a rate or a derived node. Never silent: per-edge counts and the
  first/last row the source actually returned travel as `sparse_fills` on
  `/meta`, `/health` and MCP `get_tree`, the load logs one line per metric,
  and `breakdown check` names the metrics that declare it. Prefer
  MetricFlow's `join_to_timespine` + `fill_nulls_with: 0` where the metric is
  governed in dbt; the flag is for trees with no upstream to fix.
- **`breakdown check` validates a tree without serving it** (#117, #125).
  Runs every refusal `serve` makes before it contacts a provider — discovery,
  parse (including the slice-weight grain rule 0.1.0 shipped and never
  listed), `--default-tree`, and the pre-fetch load checks — through the same
  functions, so a failure prints the sentence the server log would have
  carried. One line per tree, non-zero exit if any would be refused, no
  connection opened. A clean check means *parses and starts*, not *serves
  every window*: coverage, the per-grain join and fit readiness need data,
  and `doctor` remains the trust gate. A production tree found the grain rule
  by restarting its server; this is the place to find it instead.
- **`GET /health` reports the date the data runs through** (#117, #126).
  `data_through` is the tree-wide as-of date — the *earliest* metric's last
  covered date, because the per-grain join bounds every analysis by the
  shortest series and a frozen feed is the case where the latest date would
  keep looking fresh — with `state` (`loaded` / `loading` / `not_loaded`) and
  the load-time `short_series` record beside it, so a monitor can alert on
  a serve that is up but whose data stopped advancing. `null` before a lazy
  tree's first load and under `provider: none`; never a date taken from the
  requested window, and nothing C43 keeps off this route.
- **The RCA payload says whether the answer survives moving the reference
  window** (roadmap S23, #130). Every published number is a contrast of two
  window means, and the reference block was usually the engine's own pick
  with nothing saying whether the top cause would hold one block over.
  `run_rca` now re-attributes the same analysis window under two
  neighbouring reference blocks over the same cached fits — nothing refits,
  no existing number changes — and publishes `reference_sensitivity`:
  `stable` / `unstable` / `unavailable`, the blocks tried with what each
  said, and a `gap_range` that is a sensitivity band by name and stays out
  of `ci_95`. Two blocks are a probe, not a distribution over references.
  Rendered under the ranked causes and in the export; kept whole by
  `compact_rca` with a `how_to_read` rule.
- **`breakdown doctor` proves the inference compiler works** (#115). A new
  last check compiles and runs a trivial gradient through pytensor's own C
  backend, the path every NUTS fit takes. On macOS a broken Command Line
  Tools install passes `xcode-select --install` and a plain `clang++` test
  compile, then kills the first fit with `fatal error: 'vector' file not
  found`; `doctor` was green beside a dead sampler. Failure now carries the
  reinstall recipe; a machine with no C++ compiler warns that fits will run
  on pytensor's slow Python backend.
### Fixed

- **A parent held at 4.99 was published as a cause at about -1.6e13 (C45).**
  The constant-parent drop tested `std() == 0`, and a value with no exact
  binary form has a std near 1e-15. "Constant" is now one scale-relative test
  (`stats.effectively_constant`) shared by the drop, `_normalize`, the
  formula residual and the what-if plausibility band, in the engine and the
  UI.
- **Every provider warns when a metric returns no rows, and an empty answer
  is never stored as a snapshot (C47).** `breakdown doctor` no longer passes
  `grain claims hold` or `metric sql runs` on zero rows: fail for an explicit
  window, skip with the remedy over its default probe, warn when only some
  metrics are empty. `GET /health` takes no data edge from a series with no
  non-zero value and lists such metrics in `no_nonzero_data`.
- **DuckDB sessions are pinned to UTC and buckets are DATEs (C48),** so the
  same file gives the same numbers under any process `TZ`, and a tz-stamped
  column no longer needs `pytz`.
- **A source metric that declares `interventions` now renders (C49).** Its
  Attribution detail block (intervention rows, trend and seasonal,
  unexplained, the claim) was dropped on the Root cause tab and in the
  export, and a source target read "No upstream causes".
- **The UI shows `sparse_fills`, `short_series` and `data_from` (C50).** The
  Metric tab says how many periods a `sparse: true` metric had zero-filled
  and its last source row, a header chip counts sparse tails, and every RCA
  surface and the export flag a metric whose series ends in declared zeros or
  does not span the windows.
- **MCP tools return the refusal text HTTP returns as a 422 (C52).**
  `RuntimeError` refusals arrived as a bare `Error executing tool`. A failed
  multi-process sampler (`ParallelSamplingError`) is a 422 or tool error with
  its reason on every surface and a `fit_failed` node in RCA.
  `POST /analyze/{name}` answers 422 for a fit refusal; it answered 500.
- **An analysis no longer 500s when the trace cache evicts its own fit
  (C53).** `run_rca` and `run_scenario` hold the fits they need for the call
  and treat the cache as write-through. Reference-sensitivity alternatives
  never fit.
- **A reference window before a node's `fit_start` is settled before any fit
  (C54):** a 422 for the target, a per-node `reference_before_fit_window`
  status for an ancestor. It used to end the analysis after every fit was
  paid for.
- **A `learn_from: window` intervention extends the fit only when the
  analysis window contains it (C55).** A historical step no longer trains the
  node on the anomaly it is asked to explain. `fit_window.extended_for` names
  exactly the interventions that moved the fit's end.
- **Reference-sensitivity alternatives move by whole periods (C56).** An
  April reference one month earlier is March 1 to 31, and identical snapped
  blocks count once. New `reference_sensitivity.compared` says whether the
  verdict covers the top cause, the gap's direction, or only the direction;
  the UI and the MCP guide build their sentence from it.
- **The background warm is bounded, visible and stoppable (C57).** One fit at
  a time across all trees; a `failed` status with the error where the task
  used to die at `running`; a retry when the tree is busy; new status
  `cancelled`. Shutdown no longer waits for the in-flight warm fit, which is
  abandoned.
- **`POST /rca/{name}/slices` answers 422 naming the metric and dimension
  when the source rejects the sliced query (C58),** where it answered 500.
  `breakdown doctor` runs one sliced query per declared dimension.
- **A slice after a data file changed under a running `duckdb` server is
  refused by name until restart (C59),** where it used to disagree with the
  loaded totals and blame the dimension.
- **File stems such as `orders-2025`, `2025_orders` and `Orders Export` bind
  as written (C62).** `breakdown check` fails a `duckdb` tree whose
  `data_dir` is missing or empty. A file name containing `"` no longer
  breaks startup.
- **A rate's `mix_total.estimate` is the exact sum of the rows' mix, and it
  carries a `ci_status` (C63).** Its interval excludes bootstrap replicates
  that resampled no weight. A posterior node with a non-finite term withholds
  that term and its `unexplained` under `ci_status: "nonfinite_posterior"`.
- **A what-if no longer crashes when a co-parent of an affected formula node
  has no finite baseline (C64).** It is refused by name. The Metric tab shows
  the engine's `max_rhat`, the figure `fit_quality` rests on.
- **Smaller UI corrections.** The as-of anchor ignores a metric whose data
  edge is unknown. Intervention rows show every `ci_status` beside the "fit
  saw this window" tag and say how much more of the analysis window the
  intervention was in force for. A dropped intervention says whether it had
  no instance in the fit window or was on throughout it. An ADVI fit flagged
  for a severe posterior predictive check is no longer explained as an
  unconverged ELBO.

- **The slice `top_k` roll-up happens in the warehouse** (roadmap C32, #131).
  The `dbt` provider's sliced query now folds every value outside
  `top_k`/`values:` into `__other__` before the frame leaves the warehouse —
  ranked over exactly the two analysis windows, ties returned raw for the
  engine to break, a rate's `__other__` as Σnumerator / Σdenominator when
  its weight is provably that denominator — so a 5,000-value dimension over
  830 days costs 9,960 rows rather than 4.15 million (0.3 MB against
  133 MB). Both paths are held to the same frame on the same data; where the
  SQL cannot fold exactly (other providers, stocks, rates with another
  weight, a whole-frame snapshot) the frame is fetched whole and the
  response's new `rollup` field says which side folded and why.
  `BREAKDOWN_SLICE_ROLLUP=client` restores whole fetches for deployments
  that rely on sliced snapshots offline.
- **The RCA card and the exported report put both windows in the headline**
  (#114, #128). The dates were there since 0.1.0, as one clause of a muted
  subtitle beside the provider and timestamp, and the export's `<title>`
  named only the analysis window — a field user lost the reference window
  of an analysis they later had to reproduce. *Analysis window* and
  *Reference window* are now labelled lines under the gap on the live card
  and under the title in the export, the reference marked as chosen by the
  engine when it was, the whole periods actually compared shown when the
  grain snapped the dates, and the export's title names both. The MCP
  `how_to_read` guide tells a narrating agent to quote both windows beside
  any figure.
- **`POST /mcp` no longer redirects to `/mcp/`, and a 401 from the gate says
  what went wrong.** Starlette's mount matched only the trailing-slash form, so
  the bare URL — the one every quickstart shows — answered 307, and curl and
  several HTTP stacks drop `Authorization` on a redirect by design. Behind
  `BREAKDOWN_API_TOKEN` the redirected handshake therefore arrived with no
  token and failed with a 401 that Claude Code rendered as "Needs
  authentication", sending the next person to debug a token that was never
  seen (#116). Both spellings now reach the transport directly. The 401 carries
  `WWW-Authenticate: Bearer realm="breakdown"` (plus `error="invalid_token"`
  only when a token was actually presented, per RFC 6750) and a `detail` that
  distinguishes *no Authorization header reached the server* from *the token
  does not match*.
- **A short series that clips a whole grain now says so at load, and names
  itself.** Metrics join against their siblings at the same grain with an
  *inner* join, so one series that ends early — a frozen ad-platform feed, an
  event table with a single row — bounds the shared window for every metric at
  that grain. In 0.2.0 this was silent: the tree loaded, `/health` was ok, and
  every RCA over the missing periods failed later with "reference window …
  not fully covered" while the metric responsible stayed anonymous (#112, first
  suggestion). The load log now warns once per grain, at either edge — "day
  grain clipped to 2026-08-08 by `paid_spend` (other series ran to
  2026-08-26): 18 trailing day period(s) dropped …" — and the same facts travel
  as `short_series` on `GET /meta` (always present, `{}` when clean) and on
  MCP `get_tree` (present only when it happened): per grain and edge, the
  bounding metric(s), the clipped edge, the edge the others reached, and the
  periods lost. The join is unchanged and nothing is filled; the anonymous
  "inner join dropped N period(s)" line this replaces never said who. Per-metric
  windows and a `sparse:` declaration, the issue's other two suggestions,
  remain open.
- **A learned node with one constant parent fits on the others instead of
  failing** (#113). A parent whose series held one value across the whole fit
  window — an expected-share curve that is legitimately zero until the season
  starts — used to raise `_normalize`'s "zero variance" and cost the node its
  attribution, and every downstream question about it, until the parent
  moved. A constant regressor is not identified and carries no information
  about the gap, so it is now dropped from the design matrix with a WARNING
  and the fit proceeds; the other parents' coefficients are exactly what they
  would have been. The drop is recorded, never silent: `FitResult.parents` is
  the fitted axis of `beta`/`beta_raw`, `dropped_parents: [{parent, reason}]`
  rides on every RCA node, on `GET /metrics/{name}` and `POST /analyze/{name}`
  (beside `fitted_parents`), on `explain_metric`, and MCP `run_rca`'s
  `how_to_read` gains a line per such node; the UI keeps a labelled row for
  the parent in the coefficient and contributions tables. RCA and what-if read
  coefficients against the fitted axis rather than the DAG's parent list.
  What-if refuses, by name, a scenario that routes through a dropped parent's
  edge. A node whose parents are *all* constant is still `fit_failed`, with a
  reason that says so.

### Changed

- **The project-invariant tests check each rule's property, not the spelling
  of its guard (C61).** They read the AST and the running app, find every
  route, MCP tool, payload field, cache, fill and subset enumeration from the
  code, and add HTTP/MCP parity, token-redaction and repository-map checks.
- **Metric tab wording.** Diagnostics wording moved into `disclosures.js`
  and now matches the RCA chips: collinearity `moderate` reads "move
  together" (was "partly collinear") and the PPC p-value prints as
  "p 0.012" (was "p = 0.012").
- **`alternatives[].status` values are declared** in
  `REFERENCE_ALTERNATIVE_STATUSES`; on a week-grain scope a reference block
  that is not whole weeks now moves back by whole weeks.

- **NUTS fits integrate the local level out, and a cold RCA is about 2.4×
  faster (roadmap S25).** The level was sampled as one latent per period
  (`cumsum(σ_trend · z)`), which on a long series left NUTS integrating a
  tightly coupled 700-dimensional ridge: the demo's daily `sessions` needed
  ~263 leapfrog steps per draw and was 70% of a cold story-B RCA. It is now
  marginalized exactly by a scalar Kalman filter (a `pm.Potential`, compiled
  on PyMC's numba backend), and `trend` is recovered after sampling by
  forward-filtering backward-sampling, with the same name, dims and shape.
  **Same model, same posterior**: on six calibration worlds (twelve seeds per
  path) and the demo's four story-B nodes, every parameter's mean and 94% HDI
  and the level at its first, middle and last period agree with the old path
  within Monte-Carlo error. Measured on an M2 Max: story B's four fits
  47.0s → 19.1s (`sessions` 33.1s → 8.8s, bulk ESS 460 → 2,072), the cold
  story-B RCA 47.7s → 20.0s, and the divergences the old path threw on
  `trials_started` and `trial_conversion_rate` are gone. What a caller sees
  change: `min_ess_bulk` / `max_rhat` now cover the sampled parameters only
  (not the recovered trend states), a NUTS trace no longer carries `trend_z`
  and is about half the size, and seeded NUTS results move within
  Monte-Carlo error. One published S24 figure is corrected by it: the
  σ_obs inflation quoted for an undeclared step (1.26×) came from a fit the
  old path had not converged on (86 divergences, bulk ESS 55); the
  converged posterior says 1.02× at that step. Short (~100-period) fits are compile-bound and take
  about the same time as before. The ADVI opt-in is unchanged. **The `pymc`
  floor rises from 5.16.0 to 5.27.0**, the first release whose pytensor
  requires numba — the filter is ~3× *slower* than the old model without it.

- **Fits on Python 3.14 no longer import `pymc` once per chain.** 3.14 made
  `forkserver` the default start method on Linux, and PyMC samples each chain
  in its own process, so every fit paid the inference-stack import four times
  over: CI measured a 3.14 fit at 2-3x the 3.13 time on identical package
  versions (#111). `pymc` is now preloaded into the forkserver before the first
  fit, which brings it to ~1.45x. Both Dockerfiles run 3.14, so the demo and
  every Docker deployment were paying this on every fit. No effect under `fork`
  or `spawn`.

## [0.2.0] — 2026-08-31

A third adversarial review of the whole repo
([`knowledge/grill_2026_08_29.md`](knowledge/grill_2026_08_29.md)) ran against
this cycle's tip; every High and Medium finding was verified and fixed here
(roadmap C29–C44), alongside the S2/S3/S4/S10/S22 statistical work below.
This is a **minor** bump under the pre-1.0 contract: several HTTP surfaces
changed shape or behavior, each called out in its section.

### Breaking changes for tree authors

None. No rule in this release refuses a tree that 0.1.1 loaded. A field
report (#117) of a sliced rate refused on upgrade to 0.2.0 — its `weight` at
a finer grain than the rate — was meeting a 0.1.0 rule that 0.1.0's notes
omitted (listed there now); the tree had last loaded on a pre-release
checkout from before it.

### Security

- **`GET /metrics/{name}/query` refuses (403) whenever `GET /dag` redacts**
  (roadmap C31). With `BREAKDOWN_API_TOKEN` set, `/dag` nulled `sql`/`bind` —
  and this route, which `/dag`'s own docstring pointed callers at, handed the
  full statement (fully-qualified table names, WHERE-clause business logic) to
  anyone with no check at all. It refuses rather than nulling, because a
  redacted `sql: null` would be indistinguishable from a provider that
  legitimately has none. **Migration:** the UI's *show query* panel, and any
  script scraping this route, must send the bearer token wherever the
  redaction is in force; with no token set (the laptop default) nothing
  changed.
- **`GET /health` no longer echoes exception text** (roadmap C43). It is
  deliberately unauthenticated — orchestrators must be able to poll it — and
  it was returning the raw startup error: a parse failure leaked the tree's
  own SQL, a provider failure leaked warehouse hostnames and usernames.
  Degraded responses now carry a stable `error_kind` (`parse_error` |
  `data_load_error` | `auth_config_error` | `discovery_error`) plus a generic
  sentence; the full diagnostic lives in the server log and on the auth-gated
  `GET /trees` card (and, for discovery failures, in the index's new
  `discovery_error` field). **Breaking** for anything parsing the old `error`
  text.
- **Binding non-loopback with no token now logs an unmissable startup error**
  (roadmap C42) naming exactly what is reachable — `serve --host 0.0.0.0`
  with no `BREAKDOWN_API_TOKEN` is the container default and used to expose
  `/mcp` (which runs analyses and returns the whole tree, with DNS-rebinding
  protection necessarily off) in silence. Still permitted — `docker run`
  works out of the box — but never silently.

### Changed

- **NUTS is now the default sampler everywhere, ADVI is an explicit opt-in, and
  PSIS k̂ is what keeps that choice honest** (roadmap S2). **Breaking for anyone
  timing RCA or what-if**: `POST /rca/{name}` and `POST /simulate` used to fit
  on-demand models with mean-field ADVI; they now use exact MCMC, and a cold
  analysis takes several times longer.

  It changed because of what got measured. The old fit check asked only whether
  the ELBO had stopped moving — a question about the optimizer, which a
  well-converged *bad* approximation passes. Fits now carry **PSIS k̂**
  (Yao et al., 2018) as `khat` / `khat_status`, in three bands (`ok` ≤ 0.5,
  `suspect` ≤ 0.7, `unusable` above) plus `unavailable`, on the fit's
  diagnostics, on every RCA and what-if node, over MCP with a `how_to_read`
  entry, and in the UI beside R̂. Against the 0.7 bar, mean-field scored **10.18
  / 1.07 / 0.85 / 1.36** on the demo tree's four learned nodes, **1.04** on the
  bundled jaffle tree's one, and **1.26 / 0.88 / 1.11 / 10.43** on a second demo
  window. Not bad luck: one correlated local-level latent per period is not
  representable by a factorized Gaussian, and the same code returns 0.31 on a
  posterior mean-field *can* represent.

  **And the speed it was bought for was largely not there.** The 106-metric B2B
  reference tree — the widest here — holds exactly five probabilistic fits, and
  fitting all five took **31.3s under ADVI against 28.0s under NUTS**: exact
  sampling was the *faster* of the two, on four of the five nodes, while ADVI
  flagged all five `suspect` and NUTS returned four of five `ok`. The
  approximation does still buy time on short fit windows — the demo tree's
  cold RCAs go 10.9s → 42.3s, 8.2s → 46.2s, 2.2s → 9.8s and 5.9s → 24.1s — but
  that is tens of seconds, against coefficients that move by tens of percent.

  **What the exact sampler buys**, measured on two edges of the demo tree: one
  headline contribution moves from −108.2 to −68.8 (0.68 → 0.43 of the gap), and
  a second from −0.049 to −0.077 (57% *larger*). Both times the difference is a
  trend delta the approximation had collapsed toward zero — and because the
  coefficient absorbs that error in whichever direction its own ridge runs, the
  sign of the bias is not something a reader can infer from the payload. These
  are **point estimates**, not interval widths. On the second edge the *verdict*
  changes too: the approximation's 95% interval on the coefficient straddled
  zero and the exact fit's excludes it — under-confident about a real effect,
  not over-confident about a spurious one.

- **A NaN can no longer become a published attribution — the guards that
  existed in one module now exist once, for all three** (roadmap C29/C30/C34;
  grill H1/H6/H5). The posterior attribution branch published `estimate: nan`,
  `ci_95: [nan, nan]` and an arithmetically impossible direction probability
  when a rate parent had an undefined (zero-denominator) period inside the
  analysis window — the fit ends at the window's start, so no fit-time check
  ever saw it. It now refuses by name before any attribution math, exactly as
  the formula branch has since C17: `attribution_failed` with the parent and
  dates when the node is an ancestor, a 422 carrying the same diagnostic when
  it is the target. The slice panel gains the tree's own honesty: a slice
  constant within each window reports `ci_status:
  "degenerate_bootstrap_spread"` with interval, `prob_concentrated` and the
  `localized` verdict withheld together (it used to publish a zero-width
  interval, probability 1.0, and the verdict), and every gap test in
  `slices.py`/`simulate.py` is now scale-relative (the C5 epsilon), so a
  float-residue gap on a large node cannot publish shares in the thousands.
  The shared implementations live in the new `engine/stats.py` and
  `engine/windows.py`.
- **`POST /simulate` no longer refuses a whole scenario over an unrelated
  node's grain** (roadmap C39). The baseline loop hard-failed if *any* metric
  in the tree lacked a whole period in the baseline window, so one
  disconnected monthly metric made every sub-month what-if unusable. Only
  nodes the scenario actually propagates through may refuse it now; a node
  outside the affected cone with no baseline is omitted from `nodes` and
  named in `warnings` as `{"kind": "baseline_unavailable", …}`. **Breaking**
  for consumers assuming every tree metric appears in `nodes`.
- **Analysis routes can answer 409** (roadmap C41): cancelling a request
  releases the tree's async lock, but engine threads cannot be cancelled — so
  a second run could start beside the orphan (two NUTS working sets on a 2 GB
  box is an OOM). A per-tree thread-side guard now turns that overlap into a
  409 with a retry hint. The process-wide trace store also gained the
  `threading.Lock` its cross-tree writers always needed: concurrent RCAs on
  two trees could corrupt its eviction bookkeeping and silently disarm the
  byte budget.
- **Engine errors that used to be unhandled 500s are named answers**
  (roadmap C38/C44/C40): an empty grain join (a monthly node whose daily
  parent covers no whole month) degrades to a new per-node status
  `frame_unavailable` — or a 422 with the diagnostic when it is the target;
  a PyMC sampling failure degrades to `fit_failed` instead of ending the
  analysis; a slice whose declared `weight` sums to zero over a window is
  refused naming the metric, the weight and the remedy (it used to surface
  numpy's own "zero-size array" message); and the four response sanitizers
  that checked `isnan` now check `isfinite`, so a provider-supplied `inf`
  comes back as `null` instead of a 500.
- **The frontend's disclosure vocabulary moved to `disclosures.js`**
  (grill H7/M12/M7) — a second classic `<script>`, still no build step. Every
  fitted node's header now names its sampler (`posterior · NUTS` /
  `posterior · ADVI`, with the k̂ figure beside a clean ADVI label), the
  exported report's Methods footnote names the sampler(s) used, the five
  drifted wordings of `fit_quality: "suspect"` collapsed into one cause-aware
  note, and the what-if overlay routes through the same null-safe direction
  helper as RCA — a withheld delta no longer tints the canvas.

### Added

- **The posterior predictive check is now something you can look at** (roadmap
  S10). The Metric tab gains a **Posterior predictive check** panel under the
  posterior: the series the node was fitted on, drawn over the 50% and 95%
  quantile bands of the series its own fitted posterior generates, with the
  median replicate and the periods that fall outside the 95% band. The same
  arrays are served by the new **`GET /metrics/{name}/ppc`**.

  It answers what a p-value cannot. "`min` failed at p = 0.004" does not say
  *where*; on the demo tree's `trials_started` — a count that never drops below
  6 — the chart shows the model's 95% band running down through the zero line,
  which is the same fact in a form anyone can check.

  **Not free, despite the plan.** The check's replicate array is built inside
  the model context and discarded, deliberately: it is 3.16 MB on a 790-day fit,
  and the trace cache is budgeted in gigabytes. What is persisted instead is
  five quantiles plus the observed series — 88 kB of JSON, 0.6% of the trace it
  rides with, and now counted by the cache's own byte meter (which had never
  counted `dates` either). It lives behind its own route rather than on
  `GET /metrics/{name}`, and is deliberately absent from every RCA node and
  every MCP payload, where `ppc_status` and `ppc_warnings` already travel.

  Nothing in the chart is coloured by the verdict, and the count of periods
  outside the band carries no threshold: across four demo nodes it reads 5.6 /
  4.6 / 4.5 / 3.6% while their verdicts run `severe` / `moderate` / `ok` /
  `moderate`. A node with no fit, or one whose check could not run, says so in
  words — an empty chart reads as a clean one.


- **Every fit is now checked against its own posterior predictive distribution**
  (roadmap S3). Series are simulated from the fitted posterior and compared with
  the series the model was actually fitted on, across four statistics — `min`,
  `max`, `resid_max` and `resid_acf1` — each a two-sided mid-p posterior
  predictive p-value. The verdict rides as `ppc_status` (`ok` / `moderate` /
  `severe` / `unavailable`) with `ppc` carrying every statistic's p-value and
  `ppc_warnings` saying which failed and what it threatens: on the fit, on every
  RCA node, on every what-if node, over MCP with its own `how_to_read` entry and
  on `explain_metric`, and in the UI.

  This answers a question no existing diagnostic could. R̂, divergences and ESS
  say the sampler explored the posterior; PSIS k̂ says a variational
  approximation is close to it. Neither asks whether the *model is right for the
  metric*, and a badly misspecified node passed both in silence as long as it
  converged.

  **`fit_quality` changed meaning on the NUTS default, and it is worth knowing
  which way.** A `severe` verdict now sets `fit_quality: "suspect"` — and on an
  exact sampler it is the only thing that can — so `suspect` there says the
  model is wrong for the data rather than that the sampler struggled. Those want
  opposite responses: no re-run fixes the first. A `moderate` verdict
  deliberately leaves the gate alone.

  One statistic is deliberately absent: the series' standard deviation. `y` is
  z-scored and `sigma_obs` is free, so replicated spread matches observed spread
  by construction (measured p = 0.479 / 0.499 / 0.521 across a well-specified, a
  heavy-tailed and a count series). A statistic that cannot fail is worse than
  no statistic, because it reads as a check that passed.


- **A node whose parents move together now says so, and names them** (roadmap
  S4). Correlated parent regressors produce a well-determined *sum* and an
  unstable *split*, and the split is exactly what RCA reports. Since NUTS
  became the default each such parent already carried a wide, honest interval —
  what was missing was the diagnosis. Fits now carry **`collinearity_status`**
  (`ok` | `moderate` | `high` | `unavailable`), **`collinearity`** (the offending
  pairs with their correlations, and VIFs where a node has three or more
  parents) and **`collinearity_warnings`**, on RCA and what-if nodes, over MCP
  with a `how_to_read` entry, and in the UI on the RCA header, the node card
  and the exported report.

  Two bands rather than one, because the demo tree decided it: the deliberately
  collinear pair this item was written about measures **|r| = 0.86** over the
  window an RCA fits it on, which a single 0.9 bar would have passed in silence
  while that node's split moved 1.6 points across numeric stacks from the same
  seed. `moderate` is |r| ≥ 0.7 (Dormann et al., 2013) or VIF ≥ 5; `high` is
  |r| ≥ 0.9 or VIF ≥ 10. A node's band is a property of its *fit window*, so it
  can differ between two analyses of the same tree.

  `fit_quality` is deliberately unchanged by it — a collinear fit is a correct
  fit that is properly unsure, and the hazard is reading one parent alone.

- **PSIS k̂ now reports its own Monte-Carlo error, and the route that publishes
  it is seeded** (roadmap S22). k̂ is fitted to the tail of 1,000 sampled
  importance ratios, so it is an estimate; a variational fit's diagnostics now
  carry **`khat_se`** (its standard error) and **`khat_borderline`** (true when
  k̂ is within one `khat_se` of the 0.5 or 0.7 band edge). `khat_status` still
  names the band the point estimate falls in — nothing downstream reinterprets
  it — and the flag is the separate statement that the band is not resolved.
  `fit_quality` goes `suspect` on a borderline fit, including one whose k̂
  landed in the `ok` band: "not shown to be far from the posterior" is a weaker
  claim than "close to it".

  The error is not small — about 0.15 near the 0.5 bar and 0.2 near k̂ = 1,
  against a `suspect` band 0.2 wide — so the middle band is frequently not
  resolvable at this draw count. One of the demo tree's four learned nodes is a
  live case: `trial_conversion_rate` scores **0.854 ± 0.172**.

  `POST /analyze/{name}` also **seeds its fit** now, as `POST /rca/{name}` and
  `POST /simulate` already did. Before this, the same request twice returned
  two different posteriors — and two different k̂s about them (1.23, then 1.91,
  on one demo node). Fits from that route may therefore differ from what
  v0.1.1 returned; they no longer differ from each other.

- **`inference_method` on every fitting route.** `POST /rca/{name}` and
  `POST /simulate` join `POST /analyze/{name}` in taking
  `?inference_method=nuts|advi`, same values, same `nuts` default. Pass `advi`
  when a tree is wide or fine-grained enough that exact sampling is impractical;
  every node it fits then reports its k̂ and the warning that goes with it. A
  cached fit is reused only *upward*: a NUTS fit answers an `advi` request, an
  approximation does not answer a `nuts` one, so one viewer's triage run cannot
  decide the sampler behind another's default analysis. The MCP tools carry no
  such switch, deliberately.

  Full account in [`docs/model.md`](docs/model.md) and §3.2 of the
  [statistics white paper](knowledge/statistics_whitepaper.md).

- **`share: true` on a `kind: rate` metric** — the tree's way of saying "this
  is a proportion, bounded `[0, 1]`". Optional and additive; what it buys is
  under *Fixed*, roadmap C26. Rates that legitimately exceed their denominator
  (ARPU, AOV, sends per subscriber, a retention rate above 100%) must leave it
  off, and the startup log names any `share: true` node whose own history
  disagrees.

- **`GET /metrics/{name}` carries top-level `inference_method` and `fit_end`**
  for the fit its diagnostics describe (`null` when nothing is fitted), so no
  consumer has to infer the sampler from the presence of a k̂ (roadmap C35).
- **`POST /analyze/{name}` takes `run_id`** and reports through
  `GET /progress/{run_id}` like the other analysis routes — it holds the tree
  lock longest and was the only one that could not say what a queued viewer
  was waiting for. The progress registry also stopped evicting *live* runs
  when full (it now refuses new registrations instead, with a log line) and
  ignores updates from a cancelled run's orphaned thread.
- **A fast test loop for contributors**: `uv run pytest tests/ -m "not slow"`
  runs everything that never touches a sampler (~940 tests, about a minute)
  against the full suite's ~8; CI still runs everything.
- **`breakdown/loading.py`**: the tree-plus-provider loading pipeline,
  extracted from the FastAPI module so `breakdown doctor` no longer imports
  the web app to check a database connection.

### Removed

- **Automatic escalation from ADVI to NUTS**, and with it `MAX_ESCALATIONS`,
  the `khat_status: "escalated"` state, `diagnostics["escalated_from"]` and the
  UI's "re-fitted with NUTS" badge. An earlier cut of S2 re-fitted a
  k̂-rejected node with NUTS behind the caller's back, capped at four per
  analysis. Once the measurement showed k̂ rejecting essentially every real
  node, escalation stopped being a rescue and became the common path — at which
  point making NUTS the default is the same behaviour, stated honestly, and
  cheaper (an escalated node paid for both fits). On the opt-in path escalation
  would be worse than useless: it spends 2–20× the cost the caller explicitly
  declined. `khat_status` on a fitted node is now `ok` / `suspect` / `unusable`
  / `unavailable`, and is absent entirely on a NUTS fit.

### Fixed

- **A what-if could put 102.5% of your members in the active bucket and call it
  "above the historical max"** (roadmap C26). `POST /simulate` raised its
  `non_physical` flag on exactly one condition — a value below zero on a metric
  that had never been negative — so a rate simulated *above* its ceiling came
  back with only an `extrapolation` warning, the weaker claim. Measured on the
  White Cube demo: `member_activity_rate` at +300% simulated to **1.025** and
  said only that it was above the historical maximum of 0.3162, in the same
  response that correctly called three negative nodes impossible. Two
  impossibilities, one flagged as impossible and one as merely unusual, on the
  tab whose whole pitch is that it tells you a scenario is nonsense rather than
  returning a confident number.

  A rate can now declare that it is a **proportion**, and the flag is raised at
  both ends:

  ```yaml
  - name: customer_churn_rate
    kind: rate
    denominator: active_subscriptions   # how a window's value is formed
    share: true                         # ...and it is a proportion: 0 ≤ x ≤ 1
  ```

  A simulated value outside `[0, 1]` on such a node is `non_physical` — with or
  without history, in fitted and cold-start mode alike, because the bound is
  something the tree asserts about the metric rather than something read off a
  sample. The old floor is unchanged for nodes that declare nothing.

  **`share` has to be declared, and the reason is worth stating**, because the
  defect was originally filed believing a rate's `denominator` already implied
  it. It does not: `denominator` says how a rate aggregates over time, and the
  bundled example tree's `average_order_value` declares one (`order_count`)
  while being ~$182 an order. Inferring a ceiling from it would have reported
  the price of an order as physically impossible. `format: {style: percent}` fails the same
  test — net dollar retention is a percentage that is supposed to exceed 100% —
  and `plausible` means plausible, not possible. So the ceiling is a separate,
  explicit claim, and it is checked back against your own data at load: a
  `share: true` node whose loaded history already leaves `[0, 1]` is named in
  the startup log with its range.

  **Also fixed, on the rendering side:** `non_physical` reached only the
  panel-wide Warnings list at the bottom of the what-if sidebar, so the outcome
  card and the per-node row for the impossible node itself rendered clean — and
  the intervened node carrying the impossible value is usually not a sink, so it
  appeared nowhere but that list. Both surfaces now show it by name, and the
  flag rides per node in the API payload and over MCP (`non_physical`, beside
  the existing `extrapolation`) so an agent can tell "far outside what we have
  seen" from "cannot exist". Structural tests enumerate the bounds and fail on a
  one-sided one.

- **One node, two warm-ups, depending on the route you asked through** (roadmap
  C27). `POST /analyze/{name}` declared `tune=500` while `POST /rca/{name}` and
  `POST /simulate` inherited `fit_metric`'s `tune=1000`, so the same metric
  fitted over the same window came back from a different NUTS warm-up depending
  on which URL you called — and nothing in either payload said which. Warm-up is
  where NUTS adapts its step size and mass matrix, so that is two
  defensible-but-unequal posteriors for one question, and a fit is meant to be a
  pure function of (DAG, data, target). It was harmless while `/analyze` was the
  only NUTS path and the analyses ran ADVI, which never reads `tune`; the S2
  change above put every route on NUTS and put both budgets on the same sampler.

  `draws` had split the same way in the other direction — `fit_metric` defaulted
  to `1000`, every route passed `500` — and the UI had been telling readers
  "after 1,000 discarded tuning steps" in three places above a fit that ran 500
  of them.

  The budget is now **one set of named constants** in `breakdown/engine/model.py`
  (`NUTS_DRAWS = 500`, `NUTS_TUNE = 1000`, `NUTS_CHAINS = 4`,
  `ADVI_ITERATIONS = 20_000`) that the orchestrators, the route defaults, the UI
  and `docs/api-reference.md` all read, with structural tests that fail on a
  literal written anywhere else. **What changes for callers:** `POST
  /analyze/{name}`'s `tune` default goes `500 → 1000` — a better-adapted fit,
  ~15–30% slower on that route, still overridable per request. Nothing else
  moves: RCA and what-if already warmed up 1000 and already drew 500, so no
  attribution, interval or demo figure changes. Direct callers of `fit_metric`
  who relied on its `draws=1000` default now get 500; every caller in this
  repository passes the parameter explicitly.

  On the choice itself: 500 and 1000 warm-up steps were **not distinguishable**
  on adaptation quality when measured (5 seeds × 4 probabilistic nodes of the
  B2B reference tree — two nodes better at 1000, two worse, and the seed-to-seed
  spread at fixed settings, 3 to 196 divergences on one node, far larger than
  the gap between the budgets). So the tie was broken on cost and on honesty:
  1000 is PyMC's own default and the more conservative, it is the only direction
  that moves no published figure, and it makes the sentence the UI had been
  showing true.

- **Every MCP tool error became `Error executing tool <name>` for anyone on
  `mcp` 2.1.0** — no offending value, no list of valid metrics, no pointer at
  the tool that would have worked. The SDK released 2026-08-24 stopped
  forwarding the text of an *unexpected* exception to the caller (a sound
  hardening: a crash's message is for the server log, not the peer), and
  breakdown's refusals were raising `ValueError`/`RuntimeError`, which is
  exactly what the SDK calls unexpected. On 2.0.0 every exception's text was
  forwarded, so six carefully-written refusals had been reaching callers by
  accident. The consumer here is an AI assistant with no log to open: told
  only that a tool failed, it cannot correct the metric name, switch to
  `run_whatif`, or move the window — it can only guess. Refusals now raise the
  SDK's anticipated-failure type, so the messages arrive intact on both 2.0.0
  and 2.1.0, unchanged in wording. Genuine bugs stay terse by design. Affects
  anyone who installed `metric-breakdown` on or after 2026-08-24; upgrade to
  get the messages back.

## [0.1.1] — 2026-08-19

### Fixed

- **The UI's DAG layout died for every visitor with a cold cache** — the page
  loaded, every number was right, and the tree rendered as an unlaid-out grid
  under a "No such layout `dagre`" banner. The `cytoscape-dagre` script tag
  pinned a Subresource Integrity hash on jsDelivr's *auto-generated*
  `.min.js` (the npm package ships no minified build), and jsDelivr
  re-minifies those files whenever it upgrades Terser — so the served bytes
  drifted, the browser refused the file, and `cytoscape.use(dagre)` never
  ran. The tag now loads the package's published, unminified file (12.7 KB;
  byte-stable npm tarball content) with a hash over those bytes, and
  `index.html`'s header comment records the rule: never SRI-pin a
  dynamically generated CDN artifact. Anyone serving the UI from an earlier
  version needs this fix; nothing else changed.

## [0.1.0] — 2026-08-18

**The first published release.** The **Added** section describes the surface;
**Changed** and **Fixed** are relative to the `0.0.1` pre-release, which was
tagged on GitHub (`c0.0.1`) but never published to an index — so for anyone
installing from PyPI, all of this is new.

### Breaking changes for tree authors

Rules that refuse a tree at load rather than at analysis time. Each error
names the metric and what would satisfy it. *(Section added 2026-09-14, #117;
the slice-weight rule was not in these notes when 0.1.0 shipped.)*

- **A rate's `dimensions[].weight` must share the rate's grain** (roadmap
  C12). Slicing blends per-slice rates by the weight's value in each period,
  so a day-grain `orders` cannot weight a week-grain `aov`. A finer
  denominator is still fine for the *window aggregate*, which resamples; the
  sliced blend does not. Provide the weight at the rate's grain, or drop the
  dimension from that node.
- **Duplicate metric names are refused** (roadmap C6), and with them duplicate
  YAML mapping keys, a parent listed twice, and duplicate seasonality names.
- **`seasonality.period` must be >= 3.**
- **A formula node may have at most 10 parents**; group wider nodes under an
  intermediate `formula` node.
- **A derived node may not declare `bind`, `sql`, `dimensions` or `lags`.**
- **`denominator_reason` is refused** beside a declared `denominator`, on a
  non-rate, and when a `dimensions` block needs weights to blend.
- **A hand-written `bind: {where: …}` is a parse error**; `where` is
  import-only, and `bind.sql` already expresses any predicate an author could
  write.

### Added

- **Rates that are undefined, not zero** (roadmap 1.11). A rate whose
  denominator is legitimately zero in some periods — nobody churned that week —
  has no value there, and the engine can now say so instead of refusing to load
  the tree. Three parts:
  - **`source` is optional on a `formula` node.** With one, the node is fetched
    and *measured*: the identity is now checked against the fetched series at
    **load**, over the whole window, with a warning naming the drift and the
    worst periods. Without one, the node is **derived** from its parents and
    `unexplained` is `0` by construction — a completely different fact from a
    measured zero, so it is labelled everywhere it appears
    (`unexplained_status: "measured" | "definitional"` in the payload and over
    MCP, *unexplained — none by definition* in the RCA table, and a spelled-out
    caveat in the exported report). A derived node may not declare `bind`,
    `sql`, `dimensions` or `lags`; each is refused by name.
  - **A rate declares its `denominator`** — the tree metric its per-period
    values are weighted by. Derived where unambiguous (a `num / den` formula, an
    agreeing `dimensions[].weight`, a `bind:` ratio naming a tree metric — and,
    on the `dbt` path, a `ratio` metric's own `numerator`/`denominator` or the
    canonical safe idiom `num / nullif(den, 0)`, both of which now translate
    into a plain `num / den` formula edge instead of being silently dropped or
    left for the derivation to miss), and `dimensions[].weight` now defaults
    *from* it, so there is one source of truth. A rate that declares one
    nowhere is **warned** about by name at startup — the parser stays
    permissive, so the tree still loads — and **`breakdown doctor` fails** on
    it: the parser's job is to load the tree, `doctor`'s is to say whether it
    can be trusted, and a window value computed by the wrong arithmetic with
    nothing saying so is exactly what the fallback is not allowed to be. The
    case for the split is written up in
    [`knowledge/rate_denominator_policy.md`](knowledge/rate_denominator_policy.md).
  - **A window's rate recomputes from its components** — `Σnumerator /
    Σdenominator`, the denominator-weighted mean of the per-period rates,
    wherever a denominator is declared. **This changes published numbers** for
    every such rate's `baseline`, `actual`, `relative_change` and what-if
    baseline. It is also what makes a tree's own identities reconcile at window
    level: on the White Cube demo, `mean(churned_mrr)` now equals
    `mean(churned_subscriptions) × churn_arpu`'s window value exactly, where the
    old average-of-ratios was 0.75% off. A rate with no declared denominator
    keeps the old average, over its *defined* periods.

  **The three shipped trees now declare their denominators** (roadmap 1.11b's
  follow-through). 43 of the 52 rates across them declared none when 1.11
  landed; **8 do now**, and all eight are in the reference tree, deliberate, and
  recorded with their reason in the YAML — four mean durations whose cohort the
  tree does not carry (`time_to_lead_response`, `time_to_trial_activation`,
  `time_to_sent_new_business_proposal`,
  `new_business_opportunity_sales_cycle`), three ratios over a base that is not
  a metric there (`prospect_coverage`, `time_on_site`, `website_bounce_rate`),
  and `page_speed`, which is a **median** and so is not `Σnum / Σden` for any
  pair of series at all. Every declaration is established from evidence rather
  than a name: White Cube's five come from the dbt project's semantic manifest,
  which defines them as `ratio` metrics or as `num / nullif(den, 0)`; jaffle's
  `average_order_value` and 32 of the reference tree's come from the tree's own
  arithmetic, where `count = base * rate` makes `base` the denominator.

  **Numbers this moved.** On White Cube — the one tree whose data is generated
  from a real dbt project, so its identities genuinely hold — all five rates'
  window values now close their identity to machine precision (≤5.5e-15),
  against 0.35%–10.9% error for the average-of-ratios they replace. That is the
  evidence the denominators are right, not merely present. In the README's MCP
  transcript, jaffle's `average_order_value` moved +0.17% ($184.68 → $185.00
  baseline, $182.15 → $182.46 actual); its *relative* change and every Shapley
  figure in that section are unchanged, because `revenue` decomposes
  `per_period` rather than from its parents' window aggregates. No percentage in
  the guided tour moved, for the same reason.

  **And a rate can now say it has none: `no_denominator: "<reason>"`.** Leaving
  `denominator` off said two things at once — *nobody has looked at this metric*
  and *this metric has no denominator* — and they want opposite responses, so
  `breakdown doctor` was telling the author of a **median** to "Add
  `denominator: <metric>`", advice that cannot be followed. The answer is its
  own field: its presence settles the question, its value is the reason (an
  empty one is refused), and it survives `model_dump()` so `/dag` and every
  consumer can tell "answered: none" from "nobody said". It is refused beside a
  declared `denominator`, on a non-rate, when a `dimensions` block needs weights
  to blend, and when anything else in the tree names a denominator anyway. The
  reference tree's eight now carry their reasons in the field rather than in a
  comment; `doctor` passes and quotes them. Every rate node in an RCA response
  also reports **`window_aggregate`** — `components` (the real `Σnum / Σden`),
  or `period_mean_none_exists` / `period_mean_undeclared` /
  `period_mean_weights_unavailable`: the same arithmetic, three different facts,
  with the author's reason in `window_aggregate_reason`. The UI prints the
  distinction as a label under the number, and the export carries the reason in
  full. **Not mandatory** — making the field required is a breaking schema
  change, and it is the tree author's call, not the engine's.

  An undefined period survives the whole pipeline with a stated policy at each
  step (documented in [`docs/model.md`](docs/model.md#rates-over-undefined-periods)):
  it drops out of window aggregates, keeps its row in the grain frame so
  positional indexing stays aligned, makes its node **unfittable** over any
  window containing it (`fit_failed`, with the periods named) rather than
  imputed, and makes a formula node reading it `attribution_failed` over that
  window. A node with no defined period at all in a window reports the new
  `undefined_over_window` status instead of a number.

- **Engine.** Per-node Bayesian Structural Time Series with contemporaneous and
  lagged regressors and business-unit priors. Root-cause analysis over the
  ancestor DAG combining exact per-day Shapley attribution on `formula` nodes
  with posterior attribution on probabilistic ones, block-bootstrap credible
  intervals, an explicit `unexplained` term, and convergence diagnostics on
  every fit.
- **Per-node grains** (`grain`, `kind`) so ratio and cohort metrics are fitted at
  the grain they are meaningful at, with cohort-aligned lagged identities.
- **Dimensional slicing** — attribute a node's gap across a declared dimension,
  ranked by excess concentration, with a UI panel, MCP tool and API endpoint.
- **What-if simulation** — do-operator interventions, assumption links, Shapley
  source attribution, and a **cold-start mode** (`provider: none`) that runs the
  whole what-if machine on declared beliefs with no data at all.
- **Providers** — `mock`, `local` (MetricFlow), `cloud` (dbt Cloud Semantic
  Layer), `warehouse` (direct SQL), plus a parquet snapshot cache so a tree
  refits without touching the warehouse.
- **UI** at `/ui` — Cytoscape DAG, per-metric series and posteriors,
  point-and-click RCA, what-if builder, exportable HTML report, deep links.
- **MCP server** at `/mcp` for AI assistants, with interpretation caveats and
  deep links back into the UI. Optional bearer-token gate via
  `BREAKDOWN_API_TOKEN`.
- **`breakdown doctor`** — walks a provider's auth chain and prints copy-paste
  remediation for each failure.
- **Documentation.** [`docs/model.md`](docs/model.md) (what is fitted and how to
  read it), a [statistics white paper](knowledge/statistics_whitepaper.md)
  covering every model in the engine with its limitations and an honest rigor
  assessment, and architecture docs under `docs/ai-context/`.
- **Input validation across the analysis path** (roadmap 1.1 / T9). Every case
  below previously produced a *plausible wrong number* rather than an error,
  which is the worst failure mode this engine has:
  - **Window ordering.** `run_rca` and `shapley_attribution` both require
    `reference_start <= reference_end < analysis_start <= analysis_end`.
    Overlap is an error, not a warning — a shared period would count as both
    the normal regime and the departure from it.
  - **Window coverage.** The snapped windows must lie *fully* inside the node's
    own grain frame. A window entirely outside the data already raised; the new
    check catches the partial overlap, which silently averaged whichever
    periods happened to exist. Lagged parents are validated on their *shifted*
    windows and the error names the parent, its lag, and the shifted dates —
    the window the caller never typed but the engine actually read.
  - **Gap-free date spine.** `build_grained` rejects a grain frame with holes,
    naming up to 10 missing periods. Model time (`t = arange(len(y))`), lags,
    and bootstrap blocks are all positional, so a hole compresses the calendar
    and shifts every downstream date. Periods dropped by the inner join are
    logged even when the survivors stay contiguous.
- **`breakdown --version`** and **`breakdown.__version__`**, both read from the
  installed distribution metadata so `pyproject.toml` stays the only place a
  version is written and the two can never disagree.
- **CI matrix over Python 3.11, 3.12 and 3.13** with every provider extra
  installed, plus a **3.14 job that installs the wheel with no extras** and runs
  the same suite — so `requires-python = ">=3.11"` is tested at both ends
  instead of advertised.


- **Optional reference window with a defensible default** (roadmap 1.10). `reference_start`/`reference_end` are now optional on `POST /rca/{name}`, `GET /shapley/{name}`, `POST /rca/{name}/slices`, and the MCP `run_rca` tool: omitting both uses the *matched adjacent block* — the window ending the day before `analysis_start`, 4× the analysis length (min 28 days, whole weeks when seasonality is in the target's scope), clamped to the loaded data. Responses echo the resolved `reference_window` plus `reference_defaulted`. The reference was never the training window — the fit always uses all loaded history before `analysis_start` — and the UI, docs, and MCP tool descriptions now say so explicitly. The UI is analysis-first: pick the analysis window; the reference auto-fills (with an **auto** chip) and stays editable.
- **Per-node fit provenance in RCA output.** Posterior nodes report `fit_window` (`{start, end, n_periods}` — what the model actually trained on) and `seasonality_warnings` (identifiability diagnostics, previously log-only); the MCP `compact_rca` carries `fit_periods` and the warnings with a matching `how_to_read` bullet.
- **Provider history discovery.** `BaseDataFetcher.earliest_date(metric, grain)` — a never-raising capability implemented by all four providers — surfaces as `earliest_available` in `GET /meta`, a **history headroom** check in `breakdown doctor`, and a UI nudge to widen `--start-date` when more history exists upstream.
- **BigQuery execution for the `dbt` provider** (`pip install 'metric-breakdown[bigquery]'`). There was no connector, so a BigQuery shop was pushed onto `local` and its `mf` subprocess. The profile's `method` is honoured: `oauth` (Application Default Credentials), `service-account` (`keyfile`), and `service-account-json` (`keyfile_json`); an unsupported method is refused by name rather than falling back to ADC as somebody else. Supported adapters are now BigQuery, Databricks, DuckDB, Postgres and Snowflake. *(An earlier draft of this entry said the generated SQL "was already BigQuery-shaped". It was not — see the `DATE_TRUNC` fix below. The dialect was mapped; the SQL was malformed at two of three grains.)*
- **Opt-in authentication on every route** — `BREAKDOWN_REQUIRE_AUTH`. `BREAKDOWN_API_TOKEN` alone still gates `/mcp` only, unchanged; setting `BREAKDOWN_REQUIRE_AUTH` extends the same bearer check to every route except `/`, `/health` and `/ui` (matched on path-segment boundaries). Set without a token it refuses to serve rather than failing open. Note that it also gates the browser UI's own fetches, so that mode assumes a reverse proxy injecting the header — there is no login or cookie, which is hosted mode (roadmap 3.5).
- **A dbt metric's `filter:` is imported, not refused** (roadmap 2.17). Filters appear on roughly four of five real dbt metrics, and until now a filtered metric was skipped by name — correct, and a capability the tree author could see they did not have. `BindingSpec` gained a `where` list and `dbt_bridge` gained the resolver that fills it: `where_sql_template` is **Jinja, not SQL**, so each `{{ Dimension('order__region') }}` is resolved against the metric's own semantic model, parsed in the target dialect, and column-qualified through sqlglot's AST rather than pasted. The invariant is **total resolution or skip** — every predicate of every filter resolves or the metric stays exactly as refused as it was, so this is a strict superset of the old behaviour whose only failure mode is refusal. Still refused, by name and with a reason: a reference across a join (`{{ Dimension('customer__country') }}`), a time dimension or `metric_time` (MetricFlow renders those at a granularity), a `Metric()` call, a filter on a `ratio`/`derived` metric or one of its inputs (those become formula edges over metrics referenced by name, and a name carries no scope), and a legacy raw-SQL predicate with no `Dimension()` to resolve. **`where` is import-only** — a hand-written `bind: {where: …}` is a parse error pointing at `bind.sql`, which already expresses every filter an author could write.
- **`breakdown doctor` proves an imported filter actually narrows** — a new `filters narrow` check counts kept-vs-total rows over the probe window. It **fails** when a predicate keeps nothing (an empty or all-zero series: the signature of a predicate the warehouse accepts but reads differently) and **warns** when it excludes nothing (either vacuous over a short window, or constant-true — the silently-dropped filter this exists to prevent). Like the grain claim, it asks the warehouse rather than the metadata. `[WARN]` is a fourth result status; it is counted separately and does not change the exit code. The grain claim itself now runs **post-filter** and says how many relations it checked under one, since a line-level relation can be one row per grain under a filter and multi-row without it.
- **Two new per-node RCA statuses, `fit_failed` and `attribution_failed`**, each with a `status_reason`, plus a `ci_status` value `nonfinite_bootstrap_replicates`. A node that cannot be fitted or attributed is now reported as such and the rest of the tree still answers, where previously either condition failed the whole analysis or produced a 500.
- **A dbt metric's `fill_nulls_with: 0` is imported, narrowly, when it's provably safe** (roadmap 2.19). `join_to_timespine`/`fill_nulls_with` were refused outright — correctly, since `BindingSpec` had no way to say what fills a period with no rows. One case turns out to already agree with breakdown's own behavior rather than merely coincide with it: a `simple` metric whose aggregation isn't `average` becomes a `kind: flow` node, and every missing period of a flow node is already zero-filled unconditionally — so `fill_nulls_with: 0` on that shape produces the identical series whether accepted or refused, with or without a paired `join_to_timespine`. That one combination is now accepted; a non-zero fill, a fill on an `average`-aggregated (`kind: rate`) metric — the exact case roadmap 1.11 exists to keep from silently reading a rate's missing period as zero — a `ratio`/`derived` metric of any kind, and bare `join_to_timespine` with no fill are all still refused by name, unchanged. No general `fill:` mechanism was built. Real-project impact is unmeasured (the only complete manifest in reach is external and unavailable here) — this closes a provable subset, not a counted one.

### Fixed

- **An RCA whose target has no whole period is refused up front, with the
  grain and a working window named.** A week-grain target given the default
  "last 7 days" window used to pay for every day-grain ancestor's fit and
  then report "not analyzed — window shorter than grain" on the one node the
  user asked about, from a message that named neither the grain nor a window
  that would have worked. Now: the request is refused **before any fitting**
  (422) naming the target's grain, the offending window, and the most recent
  whole period the data holds; per-node `window_shorter_than_grain` records
  carry a `status_reason` naming the grain on every surface; the UI's window
  presets are **grain-aware** — a week-grain target defaults to "Last full
  week" (with "Last 4 full weeks" beside it), a month-grain target to "Last
  full month", both computed against the scope's real data edge rather than
  the loaded window's end — and the client validates whole-period coverage
  before submitting, so the answer arrives before the request does.
- **Cold-start beliefs respect their own declared bounds, and a ratio over a
  zero-crossing belief is refused** (roadmap C7). Baseline draws are truncated
  to the node's `plausible` bounds by rejection resampling — a
  `plausible: {min: 0}` belief could previously draw negative customer counts,
  because the bounds were consulted only after sampling, for extrapolation
  flags. `baseline: {distribution: LogNormal}` is new: `[low, high]` read as
  the central 90% interval on the log scale, the natural shape for an
  order-of-magnitude belief about a positive quantity (`low` must be > 0). And
  a formula dividing by a belief whose draws cross zero is refused with the
  divisor and remedies named, rather than publishing the Monte-Carlo mean of a
  ratio whose mean does not exist — the pre-fix behavior turned "somewhere
  between 2 and 40 signups a month" into a $2.1M CAC. Cold-start numbers move
  slightly wherever truncation bites; the centre stays a mean, deliberately,
  so per-source contributions keep summing exactly to `delta.estimate`.
- **`GET /metrics/{name}` no longer 500s on an undefined period.** It serialized
  its `time_series` unsanitized, so a single `NaN` reached Starlette's
  `allow_nan=False` encoder as an unhandled 500 for the whole metric — which is
  exactly how the White Cube demo's `churn_arpu` behaved. Undefined values are
  `null`, as `GET /series` has always done (rule 3).
- **`demo/` is rebuildable again.** `make -C demo snapshots` could not complete
  after C2 landed, because the startup fetch refused `churn_arpu`'s nine
  genuinely-undefined weeks and `/health` never reported `ok`. Invisible while
  the snapshots stayed committed.

- **No direction probability is published at exactly 1.00.** `prob_same_direction` is a proportion over 500 bootstrap replicates, so its representable values are `k/500` — there is **nothing between 0.998 and 1**, and a saturated count is the estimator running out of resolution, not a measurement of certainty. It was published as `1.0` and rendered `P(dir) 100.0%` with no qualifier on 4 of 8 contributions in one demo story and 21 of the reference tree's 105 nodes, exactly where the evidence is thinnest — C5's defect (a saturated clamp reading as certainty) on the probability side. A saturated estimate now publishes the resolution ceiling with `prob_same_direction_censored: true`, and every surface renders the bound (`>99.8%`); rendering also truncates rather than rounds, so a value below 1 can never print as `100.0%`. One estimator (`rca.prob_same_direction`) now serves `prob_concentrated` on slices and `prob_direction` in what-if too, each with its own sample size — a what-if delta with no spread at all is exact arithmetic and keeps its honest `1.0`.
- **The exported report carries the fit window, and both attribution tables disclose a lag.** The live header has said `fitted on 87 weeks (2024-06-10 → 2026-02-02)` since 2.14; the export said only `posterior · week grain, snapped to 4+4 whole weeks · ⚠ suspect fit` — so the one node flagged suspect shipped that verdict with no way to see what the fit was made of, in the surface that circulates without its author. Separately, a contribution carrying `lag` and `parent_windows` was **measured over a different window than the header names**, and neither the live table nor the export said so: the live table now carries a `lag 1 week` chip with the shifted windows in its tooltip, and the export prints them in full.
- **An undeclared `direction` no longer becomes a confident wrong claim.** `MetricDefinition.direction` defaulted to `up_is_good` and `/dag` serializes with `model_dump()`, so "the author did not say" reached the browser indistinguishable from "the author said up is good" — and app.js's own `|| "up_is_good"` fallback could never fire, because the field was never missing. `churn_arpu`, rising 18.5% and carrying 27.3% of the damage on a node down 32.1%, rendered **green for "improved"**. The field is now `Optional`, defaulting to `None`, and an undeclared metric renders like `neutral`: arrow and sign, no good/bad colour, with a legend row saying why.
- **An empty date parameter is a 422, not a 500.** `pd.Timestamp("")` is `NaT`, which satisfies a `str` annotation, passes every `is None` guard and reaches `snap_window`, where `NaT.normalize()` raises `AttributeError` — so any client submitting a cleared date field got an unhandled 500, while `analysis_start=banana` correctly 422'd. Two routes had run the ISO check inline and their four siblings had not; every date parameter on every route is now one annotated type, `ScenarioRequest`'s baseline window carries the same check, and `grains.to_date` refuses `NaT` inside the engine so non-HTTP callers get a `ValueError` naming the parameter.
- **A constant parent no longer ships a zero-width interval flagged `ok`** (roadmap C4). A parent held at the same value across the window — an unlaunched feature, a stock held flat, a seasonal business's off-season — made every bootstrap replicate resample the same number. The interval and its `prob_same_direction` are now withheld with `ci_status: "degenerate_bootstrap_spread"`; **no published `ci_95` is zero-width by any route**. Confirmed in production before the fix: an intensity node identically zero across a reference window shipped `ci_95 = [0.00, 24.94]` with `ci_status: "ok"`, on the parent the analysis then ranked first at ~89% of the gap.
- **Duplicate metric names are refused** (roadmap C6), before the DAG is built, naming each definition's position and source. Two definitions sharing a name used to collapse into one node carrying the *union* of both their parents while only the last one's priors were validated — so declared priors landed on the wrong coefficient axis. Asking what else collided the same way found three more: **duplicate YAML mapping keys** (PyYAML keeps the last, so a repeated `priors:` or `dimensions:` entry vanished silently), **a parent listed twice** (which made the UI display every later coefficient against the wrong parent), and **duplicate seasonality names** (which died at fit time with a PyMC error that never mentioned the tree).
- **The auto-defaulted reference window accounts for declared lags.** A defaulted block starting within `max_lag` of the data start was rejected by the engine's own coverage check, 422-ing on a date the user never typed — a short-history trigger, so a new client's first weeks. Explicit windows still fail coverage as before.
- **`MIN_FIT_PERIODS` is enforced on every fit path.** It was checked only when `fit_end` was passed or the node declared lags, so `POST /analyze`'s default fitted a **three-observation** series and reported `fit_quality: "ok"` while `breakdown doctor` called the same metric not fittable. Now one check on the one path, counting whole periods at the node's grain after every trim the fit actually applies.
- **A date column with per-row timezone offsets no longer crashes the fetch** — i.e. any daily window crossing a DST boundary on psycopg2 or Snowflake. Each row's own zone is dropped, keeping the date it labels; converting to a common zone (which pandas' own error message suggests) would move rows either side of the boundary by a day, turning a crash into a silent wrong number.
- **`POST /simulate` refuses in terms of the scenario you ran** instead of leaking `Column 'x' has zero variance — cannot normalize`. It still refuses rather than degrading the way `POST /rca` does, and deliberately: a scenario propagates along the DAG, so a node with no estimable coefficient would make every node downstream report a delta missing one of its parents' effects.
- **UI honesty pass.** A metric whose gap is exactly zero rendered **green with an upward arrow** (`0 >= 0`); the live attribution table omitted `components.trend`, which the exported report already showed, so shares summed to 108.5% and `unexplained` was understated; `fit_quality` was rendered nowhere at all, and the Metric tab told users an ADVI fit had "no convergence diagnostics" when the engine had checked and *failed* it; a `direction: down` goal missed by 3x filled its progress bar to 100%; a withheld `prob_same_direction` drew an edge at full opacity, identical to certainty; `share_of_gap: null` rendered as `0.0%`. Window advisories, `reference_defaulted`, `seasonality_warnings` and `ci_status` explanations now reach the exported report, which is read without its author present.
- **A blocked CDN no longer reports "can't reach the server".** `isTransient` treated any error without a `.status` as a dropped connection, so a `ReferenceError` from an unloaded `cytoscape` produced a retry banner against a perfectly healthy server. Library failures are now diagnosed by name and host, and all four vendored scripts carry `integrity` hashes.
- **`GET /meta.data_through` reports `null` for a metric whose data edge is unknown** instead of omitting it, so "we don't know" stops being indistinguishable from "no such metric" in the tree-wide freshness anchor.

- **Seasonality no longer fits unidentifiable Fourier harmonics.** A harmonic
  `k` carries `k / period` cycles per grain step, so Nyquist requires
  `2k < period`; below that the design column is identically zero or collinear
  with another, and the parameter is pure prior — sampled but never informed by
  data. Unconditionally fitting 2 harmonics meant `period: 2` fit three such
  parameters, `period: 3` two, and `period: 4` one. Harmonics are now filtered
  by `identifiable_harmonics(period)` (periods 3–4 keep one, ≥ 5 keep both) and
  dropped harmonics are reported in the `seasonality_warnings` diagnostic,
  alongside the existing not-enough-data warning.
- **The bundled example stopped shipping a documented pitfall.** The `period:
  365` annual component is gone from `jaffle_shop_tree.yml` and the B2B MRR
  reference tree: identifying it needs two full years inside the *fit* window,
  and RCA fits stop at `analysis_start`, so it only ever soaked up degrees of
  freedom the parents needed.


- **A zero denominator in a formula no longer 500s.** `formula: "revenue / order_count"` with a single zero-denominator period returned a bare 500 with `KeyError: '__import__'` — the restricted-globals sandbox around formula evaluation broke numpy's own warning machinery — and, once past that, a NaN through every attribution, interval, `unexplained`, `interaction` and `ranked_causes` score, reaching the JSON encoder as a second 500 and the MCP payload as `null`s. Now a 422 naming the offending parent series, its window and the dates; an ancestor that fails this way degrades to `attribution_failed` with its own gap still reported. `_align_to_spine` manufactures exactly this zero by design for a `kind: flow` denominator, so a seasonal business hit it in normal operation (roadmap C17).
- **A `flow` metric that starts partway into the loaded window no longer fills silently.** Periods before the source's first row were zero-filled with no warning of any kind — 19 invented zeros in the reproduction — and the model trained on them, giving a node that did not exist yet a manufactured level shift and trend that RCA could rank as a cause. The fill still happens (trimming would delete those periods for every metric at that grain, since per-grain frames inner-join), but it now warns and names the periods it invented (roadmap C18).
- **BigQuery `DATE_TRUNC` arguments were reversed at day and month grain**, so every day- and month-grain query generated for a BigQuery warehouse was malformed and only week was usable. The week override was wrong too for the common case, since BigQuery's `DATE_TRUNC` takes a `DATE` and a dbt fact table's time dimension is typically a `TIMESTAMP` — so BigQuery had no fully working grain rather than one. All three grains now emit `DATE_TRUNC(CAST(col AS DATE), PART)`.
- **One zero-variance series no longer aborts the whole tree RCA.** A parent held identically at zero across the window — an unlaunched feature, a seasonal business's off-season — made the fit raise and returned nothing for any node. That node is now reported `fit_failed` and every other node is still attributed.
- **An out-of-range RCA window is refused before fitting**, not after paying for every ancestor's fit and then returning 422.
- **`GET /metrics/{name}` no longer blocks the event loop.** The posterior summary ran synchronously in an async handler — 1.1s of process-wide outage per call on an 830-day fit, on every call, scaling with `draws`. Now off-thread and memoized on the fit (1.19s → 0.02s on repeat).
- **`GET /dag` no longer publishes `sql` and `bind` to unauthenticated callers** when `BREAKDOWN_API_TOKEN` is set — those blocks carry fully-qualified table names and WHERE-clause business logic.
- A non-ASCII `Authorization` header returns 401 rather than raising `TypeError` and returning 500.
- **The MCP payload no longer hides why a node was skipped.** `compact_rca` shrank every non-`ok` node to `{status, grain}`, dropping the `status_reason` that names the offending parent and dates, and the `gap` an `attribution_failed` node still measures — so an assistant saw a bare label and could only narrate it as "nothing happened there", which is the one reading it must not reach. Both are kept now, and `how_to_read` carries a bullet saying a non-`ok` node is a gap in the analysis and that `ranked_causes` is incomplete whenever one is present.
- **The UI no longer renders a node it could not analyze as an improvement.** `applyRcaOverlay` tinted on `node.gap >= 0`, and `null >= 0` is `true` in JavaScript, so a `window_shorter_than_grain` node had always shown green with an upward arrow. All three non-`ok` statuses now render in one *not analyzed* vocabulary across the canvas, ranked causes, attribution detail and the exported report, with a count in the RCA summary — which matters because `ranked_causes` includes every node in scope, so a failed node can top the ranking while everything upstream of it silently scores zero. Separately, `ci_status: "posterior_only_single_period"` had never been rendered at all, so a withheld interval read as a clean one.
- **FastAPI 0.137.0 and newer are confirmed supported, and `fastapi` stays unbounded.** 0.137.0 changed `include_router` to append one lazy `_IncludedRouter` node per include rather than copying each route into the parent, so `app.routes` is no longer a flat list of routes — which made a CI check that walked it report a fresh no-extras install as missing every data route. Nothing was missing: all 25 paths and all 25 unique operation ids are present, and every endpoint serves, on every fastapi from 0.135.2 to 0.141.1 and against starlette 1.0.0 through 1.6.0. The check now reads `app.openapi()`, and a new invariant asserts that every route on the shared router is reachable at both its bare and its `/trees/{tree_id}` path — the property the single-router design exists to guarantee — so a genuinely missing alias fails as a missing route rather than as a documentation problem.
- **A metric matching no rows no longer kills startup on the `local` provider.** `mf` writes a zero-byte CSV — not even a header — when a metric's filter matches nothing in the window, and `pd.read_csv` raised `EmptyDataError` before the frame ever reached `_align_to_spine`, whose contract already covers the case ("a source returning no rows at all keeps the full fill for flows"). A seasonal tree with a product stream that has not gone on sale yet could not load at all. The empty result is now warned about and passed through, so a flow fills to zero and a rate still errors, matching every other provider. Reported from an outside deployment.

### Changed

- **License: Apache-2.0 → FSL-1.1-ALv2** (2026-08-13, during pre-release
  development). `0.1.0` is the first release breakdown publishes anywhere, and
  it ships under the [Functional Source License](LICENSE) — no published
  artifact and no deployment ever carried Apache-2.0, so nobody's terms
  changed underneath them. What the license means in practice: anyone may
  read, run, self-host, modify, fork and build on breakdown, commercially or
  otherwise; the one excluded use is offering it (or a substitute for it) as a
  competing commercial product or service. And the openness is not
  indefinitely deferred: the license itself contains an **irrevocable grant
  converting each release to Apache-2.0 two years after it ships**, so every
  version of breakdown becomes plain open source on a fixed clock. The intent
  is to be as open as a small team can afford to be while preventing a larger
  vendor from reselling the engine against it — the license points at
  competitors, not at users. For completeness: the pre-release `c0.0.1` tag
  and the git history before 2026-08-13 were published under Apache-2.0, and
  that grant is irrevocable for those snapshots — anyone who took the code
  then keeps Apache-2.0 rights to what they took.
- **`ranked_causes` no longer saturates, and no longer lists non-causes** (roadmap C5). A hop now weights a parent by `min(|share|, 1)` divided by the node's *cancellation factor* — how much gross parent movement the decomposition needed in order to net out to the gap — so a parent explaining 165% of a gap scores **below** one explaining a clean 80%, which is what a share far past 100% always meant. A node's parents' weights sum to at most 1, so a hop can no longer inflate influence. Rows for nodes no hop ever reached are dropped (`via` is never `null`); a node that *was* reached and explains nothing stays, scored 0.0, with its provenance.
- **The bootstrap's block-length cap is `n // 4`, not `n // 2`** (roadmap C4). Measured: the old cap gave a resampled-to-true variance ratio of 0.46-0.63 for every window of 16 periods or fewer and was non-monotone in window length; the new one gives 0.74-0.90 and is monotone. **Intervals on windows shorter than ~28 periods are now wider**, including slice intervals, because they were previously too narrow - this changes published numbers.
- A structurally absent `components.seasonal` is **omitted** rather than reported as `{estimate: 0.0, ci_95: [0.0, 0.0]}`. A zero-width 95% interval asserted infinite precision about a term the model never contained.

- **`seasonality.period` must now be >= 3** (was >= 2). A period of 2 is at the
  Nyquist limit of its own grain and is unidentifiable at any sample size — a
  config error, not a data shortage, so it is rejected at parse time.
- **Provider SDKs are now extras.** `pip install metric-breakdown` installs the
  engine, API, UI, MCP server and the `mock` provider — 70 packages / ~390 MB,
  down from 138 / ~640 MB. Real providers opt in:
  `metric-breakdown[dbt]` for `local` and `cloud`, `metric-breakdown[databricks]`
  for `warehouse`, `metric-breakdown[all]` for both. Selecting a provider whose
  extra is absent raises `MissingProviderExtra` naming the exact `pip install`,
  and `breakdown doctor` reports it as its own check with the downstream
  connectivity checks skipped rather than failing misleadingly.
- **The base package supports Python 3.14.** It could not before, because
  dbt-core was a hard dependency and its `mf` binary does not run there. The
  `dbt` extra is still 3.13-and-earlier.
- **Dependency floors lowered** to versions the suite is actually verified
  against (`numpy>=1.26`, `pandas>=2.1`, `pymc>=5.16`, `pydantic>=2.7`,
  `fastapi>=0.115`, `networkx>=3.1`, `uvicorn>=0.27`, `arviz>=0.22`), so
  breakdown stops forcing a resolver conflict on stacks that are a few months
  behind. `mcp>=2.0` is unchanged — the server genuinely uses 2.x APIs.


- Engine entry points `run_rca` / `shapley_attribution` take their window arguments as keyword-only (Python callers passing windows positionally must update; the HTTP/MCP surface is unchanged and fully backward compatible).
- UI window presets are analysis-only (`Last 7 days`, `Last 14 days`, `Last full week`); the `First 60% vs rest` and `vs prior 28d` pairs are gone — the auto reference subsumes them. RCA deep links are rewritten from the resolved windows after each run; existing four-param links replay unchanged.

- A formula node may have **at most 10 parents**. Exact Shapley is a full coalition enumeration, so cost doubles per parent (10 ≈ 3.5s, 12 ≈ 20s) and RCA runs it six times per node while holding the tree's lock. Wider nodes are refused by name; the remedy is to group parents under an intermediate `formula` node, which preserves the identity and keeps every attribution exact.
- `POST /rca/{name}/slices` now requires its windows to lie inside the loaded data window, and refuses with a 422 naming that window instead of asking the provider for the range you typed.
- The trace cache is bounded by **bytes** rather than entry count (`BREAKDOWN_MAX_TRACE_BYTES`, default 512 MiB). A cached fit scales with the loaded window — 13.4 MB on an 830-day one — so 256 entries could reach ~3.4 GB and no entry count was safe. `slice_cache` and `flow_cache` are bounded too.

### Known limitations

Stated up front rather than discovered later; all are documented in
[`docs/model.md`](docs/model.md) and assessed in §3 of the
[statistics white paper](knowledge/statistics_whitepaper.md):

- **RCA defaults to mean-field ADVI**, whose credible intervals are
  systematically narrower than the truth. Confirm anything load-bearing with
  `POST /analyze/{name}?inference_method=nuts&fit_end=<analysis_start>`. Fixing
  this is the first item in the roadmap's
  [statistical rigor workstream](knowledge/roadmap.md#statistical-rigor-s--a-standing-workstream).
- **`ranked_causes` is a documented heuristic**, not a probability — a triage
  ordering. Read the per-node contributions and their intervals for rigor.
- **The DAG is your hypothesis.** breakdown quantifies the edges you declare; it
  does not discover them, detect confounders, or prove causality.
- **The `dbt` extra requires Python ≤ 3.13** (dbt-core's `mf` binary does not run
  on 3.14). The base package supports 3.11–3.14.

<!-- `0.1.0` is the settled version for the first release, but no `v0.1.0` tag or
GitHub release exists yet, so `releases/tag/v0.1.0` would 404. On cutting the
release, tag `v0.1.0`, point the link below at
`releases/tag/v0.1.0`, and open a fresh `## [Unreleased]` section above it with
`[Unreleased]: .../compare/v0.1.0...HEAD`. Note that cutting the GitHub release
*is* the publish: `.github/workflows/publish.yml` triggers on `release:
published` and uploads via Trusted Publishing. -->
[0.1.1]: https://github.com/PolycultureResearch/breakdown/releases/tag/v0.1.1
[0.1.0]: https://github.com/PolycultureResearch/breakdown/releases/tag/v0.1.0
[0.2.0]: https://github.com/PolycultureResearch/breakdown/releases/tag/v0.2.0
[0.3.0]: https://github.com/PolycultureResearch/breakdown/releases/tag/v0.3.0
[0.3.1]: https://github.com/PolycultureResearch/breakdown/releases/tag/v0.3.1
[Unreleased]: https://github.com/PolycultureResearch/breakdown/compare/v0.3.1...HEAD
