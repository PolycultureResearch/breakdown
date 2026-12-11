# Backend Architecture: Bayesian Engine

The `breakdown` backend uses PyMC to perform Bayesian inference on metric relationships defined in a YAML metric tree.

For the statistical assumptions and how to interpret results, see `docs/model.md`.

---

## Module map

```
breakdown/
  __init__.py      # `__version__`, from importlib.metadata — pyproject.toml is the only source
  parser.py        # YAML → Pydantic models → NetworkX DAG (typed nodes) + cross-node grain rules
  formula.py       # Shared formula AST validation + safe eval (used by parser, engine, data_fetch)
  grains.py        # ALL grain arithmetic: period floors/snapping/steps, kind-aware
                   # resample_up, GrainedData (per-grain frames), BOOT_BLOCK
  data_fetch.py    # BaseDataFetcher + Mock / Local / Cloud / Warehouse implementations
  loading.py       # tree + provider → aligned GrainedData: build_fetcher, fetch_all_metrics, the load-time checks
                   # (provider SDKs are optional extras — imported lazily, never at module scope)
  dbt_manifest.py  # in-tree Pydantic models for dbt's semantic_manifest.json (no MSI dependency)
  dbt_bridge.py    # dbt's target/semantic_manifest.json → BindingSpec per node (no dbt Cloud)
  dbt_sql.py       # BindingSpec + grain + window (+ dimension) → dialect SQL via sqlglot
  dbt_provider.py  # the `dbt` provider: profiles.yml → connection → generated SQL → spine
  engine/
    model.py       # fit_metric() — BSTS via PyMC; compute_shapley(); summarize_trace()
    rca.py         # run_rca() + shapley_attribution() — all window-over-window attribution
    warm.py        # plan_warm_fits() — which fits each metric's default analysis needs (3.10)

    stats.py       # shared uncertainty vocabulary: bootstrap, degeneracy guards, direction probability
    windows.py     # shared window→scalar vocabulary: node_window_value, rate_window_method
    slices.py      # slice_attribution() — dimensional slicing of one metric's gap (pure, no I/O)
    simulate.py    # run_scenario() — do-operator what-if; fitted (posterior draws) or cold start (data=None)
    progress.py    # report() — advisory progress callbacks; swallows callback exceptions
    compile_cache.py  # ensure_safe_compile_cache() — own numba cache dir; never reads an older PyTensor's (C65)
  api/
    main.py        # FastAPI app — routes, lifespan, the bearer-token gate, per-tree state wiring (composition moved to loading.py, roadmap grill M9)
    trees.py       # TreeState (one per tree) + the process-wide TraceStore, discovery
  mcp/
    server.py      # MCP server — 6 tools over the same engine/state (mounted at /mcp)
    shaping.py     # MCP response compaction, how_to_read caveats, UI deep links
  cli.py           # Console entry point (`breakdown serve` / `doctor` / `check` / `--version`)
  check.py         # `breakdown check`: serve's pre-fetch refusals, offline (#117)
  doctor.py        # Provider connectivity checks — reuses the real fetchers
  snapshots.py     # Parquet read-through cache at the fetcher boundary (roadmap 2.4)
  static/          # UI files (inside the package so the wheel ships them)
  examples/        # Bundled default tree (jaffle_shop_tree.yml)
```

Design rules:

- The engine is **stateless**: `fit_metric` is a pure function (DAG + data + target → trace). The only trace cache lives in `app.state.traces`; `run_rca` receives it as an argument and adds on-demand fits to it in place.
- All attribution (window means, Shapley over windows, posterior attribution) lives in `engine/rca.py`. `engine/model.py` keeps only the pure Shapley enumeration. The statistics the three attribution modules share — the block bootstrap, the degeneracy guards, the scale-relative gap epsilon, `direction_fields` — live once in `engine/stats.py`, and the window→scalar rules (`node_window_value`, `rate_window_method`) in `engine/windows.py` (roadmap C30): three drifting private copies of "percentile pair, withheld if degenerate" are how grill-2026-08-29 H1/H6 happened, so the shared implementations are public names imported by `rca.py`, `slices.py` and `simulate.py` alike.
- **Parent order is load-bearing:** everywhere, parents come from `list(dag.predecessors(name))`; this is the axis order of `beta`/`beta_raw`. Any new component must use the same call.
- **Grain logic lives only in `grains.py`.** Every node is fetched/fitted/attributed at its own declared grain (`fit_grain(dag, node)` == the node's grain, guaranteed by parse-time rules); engine entry points accept `Union[pd.DataFrame, GrainedData]` via `ensure_grained()` — a plain wide daily frame wraps as all-day flow metrics, which keeps tests and legacy call sites working unchanged.

---

## `parser.py`

**`MetricDefinition`** — Pydantic model for one metric node. Fields: `name`, `source` (**`Optional`** — omitting it declares a *derived* node, legal only on a `formula` node; the computed field `derived` == `source is None` and travels through `model_dump()` so `/dag` carries it), `denominator: Optional[str]` (rate-only: the tree metric whose per-period values weight the rate over a window — see 1.11b below), `no_denominator: Optional[str]` (rate-only: **the third state of that field** — its presence is "asked and answered, this rate has no denominator" and its value is the reason, which is refused empty. A separate field rather than a sentinel on `denominator`, because PyYAML parses `none` as the string `'none'`, `null`/`~` as `None` (indistinguishable from unset) and `no` as the *boolean* `False`; and a plain field rather than `model_fields_set`, because that does not survive `model_dump()` and `/dag` serializes that way — the C21 defect exactly), `grain` (`day`|`week`|`month`, default day), `kind` (`flow`|`stock`|`rate`, default flow), `description`, `sql` (warehouse provider only), `parents`, `formula`, `priors: Dict[str, Prior]`, `lags: Dict[str, int]` (grain steps at the node's grain), `seasonality: List[Seasonality]` (periods ≥ 2, in grain steps), `trend: Optional[TrendConfig]` (the level's step-size prior `sigma`; roadmap S8's `kind` — `level` / `local_linear`, unset = the default `trend_kind` resolves — and `slope_sigma`), `baseline: Optional[AssertedBaseline]` (cold-start asserted operating point — `{low, high}` read as a central-90% Normal interval, numeric shorthand coerced to a degenerate point; units are mean per native-grain period, i.e. what a fitted `window_mean` baseline would be), `plausible: Optional[PlausibleRange]` (cold-start honesty band — optional `min`/`max`, at least one required, stands in for historical min/max in what-if extrapolation flags), `share: Optional[bool]` (rate-only, refused on a flow or a stock: **this rate is a proportion, bounded `[0, 1]` by construction** — read by `simulate._structural_bounds` to raise `non_physical` rather than `extrapolation`, in both modes and both directions. Never inferred: a `denominator` says only how the rate aggregates over time and `average_order_value` has one; `Optional` rather than defaulting to `False` for C21's reason, so an undeclared node serializes as undeclared), `dimensions: Dict[str, DimensionSpec]` (declared slicing dimensions — `source` is the provider dimension id, `top_k`/`values` bound cardinality, `weight` names the blend metric for rates, `sql` is reserved for the warehouse contract; the `region: customer__region` string shorthand coerces; analysis-time only, never touches fetching/fitting/attribution), `format: Optional[MetricFormat]` (UI display hint — presentation only, coerced from the `format: currency` string shorthand), `direction` (`up_is_good`|`down_is_good`|`neutral`, UI goodness coloring only — never touches modeling; **`Optional`, defaulting to `None`**, because `/dag` serializes with `model_dump()` and a display default would reach the browser indistinguishable from a declaration — the UI renders `None` like `neutral`, and `_validate_goal` reads `is not None` rather than `model_fields_set`). Validators enforce: formula is arithmetic-only AST and references only parents; prior keys are `"coefficient"` or a parent name; lag keys are parents, values are ints ≥ 1 (with `formula`, lags declare a cohort-aligned lagged identity — `A[t] = f(parents shifted back by their lags)`); `expected_signs` keys are parents with values `positive`/`negative` and are rejected on formula nodes (no learned coefficients to check); `baseline` is rejected on formula nodes (theirs derive per-draw from parents so the identity holds — an asserted one could contradict it); dimension names are identifiers, `weight` is rate-only and required on rates — but it now **defaults from the node-level `denominator`** rather than the other way round (roadmap 1.11b), and a `weight` disagreeing with it is a parse error, so the blend weights and the window aggregate cannot be built from two beliefs about one ratio; `Parser._validate_denominators` resolves the remaining case (a `bind` ratio naming a tree metric), checks the denominator exists, is not itself a rate, and is not coarser than the rate, and returns **two** inventories — `Parser.rates_denominator_unanswered` (the lint: nobody has said) and `Parser.rates_denominator_none` (name -> the author's reason). Two, not one, because a node in the second is a finding rather than outstanding work: `doctor` passes and quotes the reasons instead of advising a denominator that for a median cannot exist, and `tests/test_project_invariants.py` holds the unanswered count of every shipped tree at zero. `no_denominator` is refused beside a declared `denominator`, on a non-rate, and whenever a derivation source (formula, `dimensions[].weight`, `bind` ratio) names a denominator anyway — the sources are evidence and the field is a claim about the evidence, so a contradiction is the author's to resolve); classic day-grain seasonality periods (7/30/365) on a non-day node warn; and a **ratio-shaped name that never declared `kind`** warns (`_RATE_SHAPED_NAME` matches `rate`/`ratio`/`pct`/`percent`/`share`/`ctr` as a word, an `average_`/`avg_`/`mean_`/`median_` or `time_to_` prefix, or an infix `_per_`). That last one is gated on `"kind" not in self.model_fields_set`, so it fires only when the default was inherited — writing `kind: flow` explicitly silences it. Deliberately a warning: it is a naming heuristic, a genuinely additive `orders_per_day` would match it, and refusing to parse a valid tree is worse than the default it is guarding against.

**Cross-node grain rules** (`Parser._validate_grains`, needs both edge endpoints so it runs after the DAG is built): a parent may never be coarser than its child (downward disaggregation undefined); a finer parent must be an auto-aggregatable `flow`/`stock` whose grain **nests** in the child's (days tile weeks/months; weeks straddle month boundaries, so week-under-month is rejected); finer `rate` parents are rejected (declare the rate at the child's grain).

**Accumulating stocks (roadmap S26).** `MetricDefinition.accumulates: Optional[Accumulation]` (`inflows`, `outflows`, `exit_rate`; `extra: forbid`, so a misspelled `outflow:` is refused rather than turning Form F into a pure accumulation). `Accumulation.form` is `"flows"` or `"rate"`, `.paths` the parent list (inflows, then outflows in Form F or the exit rate in Form R), `.exit_rate_source` `"outflows"` / `"implied"` / `None`. `check_accumulates` runs before every validator that reads `parents`, because it **sets** them from `.paths`, so `list(dag.predecessors(stock))` is the path order everywhere; it refuses a non-stock, no `source`, author-written `parents`, and every regression declaration (`formula`, `lags`, `priors`, `expected_signs`, `interventions`, `baseline`, a non-Gaussian likelihood), and caps the paths at `engine.rca.MAX_ACCUMULATION_PATHS` (function-scope import, like `MAX_SHAPLEY_PARENTS`). `MetricTreeConfig.add_derived_exit_rates` appends one `MetricDefinition` per Form R stock: `kind: rate`, `denominator` the stock, `exit_rate_of` the stock, no source and no formula (`check_source_is_optional_only_on_a_formula` lets exactly that through), and refuses a name collision. `refuse_handwritten_exit_rates` (a `mode="before"` validator on the raw mapping) refuses `exit_rate_of` in YAML. `Parser._validate_accumulations` needs the node set (every flow exists and is `kind: flow`; a Form R stock's outflows obey the parent grain rules though they are not parents), and `Parser._derivation_order` replaces topological order for derived series: an exit rate depends on its stock's inflows and outflows, which are not its parents.

**`Parser`** — wraps `MetricTreeConfig` + a `networkx.DiGraph`.
- `parser.dag` — the compiled DAG. **Each node stores its validated model under the `definition` key**: `dag.nodes[name]["definition"]` is a `MetricDefinition` (attribute access, not dict `.get`). This is the single source of truth downstream.
- `parser.get_metric(name)` — O(1) lookup via the DAG.
- `parser.get_topological_order()` — nodes in dependency order.

---

## `formula.py`

AST validation (`validate_formula`), name extraction (`referenced_names`) and safe evaluation (`eval_formula`) — shared by the parser, the engine and `data_fetch`. The expression is arithmetic-only over parent names; calls and attribute access are rejected, and `eval` runs with `{"__builtins__": {}}` as its globals.

A zero denominator yields numpy's own `inf`/`nan` rather than raising; callers decide what a non-finite value means for them (`shapley_attribution` refuses to attribute one, naming the offending series).

⚠️ **The `np.errstate` block around the `eval` is load-bearing, not cosmetic.** numpy reports divide-by-zero and invalid-value conditions through Python's *warnings* machinery, which resolves `__import__` from the **calling frame's globals** — and those globals are deliberately `{"__builtins__": {}}`, which is exactly what makes the `eval` safe alongside the AST allow-list. So the very first zero denominator used to die with `KeyError: '__import__'` instead of producing `inf`. Silencing the conditions means that path is never entered. Do **not** "fix" a future recurrence by putting `__import__` (or any other builtin) back into the eval globals — that reopens the sandbox. Keep the allow-list and the empty builtins exactly as they are.

---

## `data_fetch.py`

### Provider SDKs are optional extras

Only `pymc`/`pandas`/`fastapi`-class dependencies are unconditional. `dbtsl` (cloud), the MetricFlow `mf` binary (local), `databricks-*` (warehouse), `sqlglot` (dbt) and `duckdb` (duckdb) ship as the `dbt`, `databricks`, `dbt-bridge` and `duckdb` extras, so **nothing provider-specific may be imported at module scope** — `api/main.py` imports `data_fetch`, and a module-level `import dbtsl` would make a base install unable to start the server.

The rules, all in `data_fetch.py`:

- `PROVIDER_EXTRAS` maps provider type → extra name; `MissingProviderExtra` (a `RuntimeError`, deliberately **not** an `ImportError`) is what a missing extra raises, carrying the literal `pip install 'metric-breakdown[…]'` to run.
- `_require_module(module, provider, extra)` is the only way a provider SDK enters the process. `provider_extra_missing(provider)` is the non-raising form, used by `doctor.check_provider_extra` and by tests to skip themselves.
- **The check belongs at the point of use, not in `__init__`.** Constructing a fetcher is pure config and must stay free of SDK requirements: a tree can name `local` and be served entirely from committed snapshots (the white-cube demo does exactly this), so `LocalDataFetcher.__init__` must not demand `mf`. `LocalDataFetcher` checks in `_run_mf_query`, `WarehouseDataFetcher` in `_connect`, and the `duckdb` provider in `dbt_provider.open_data_dir` — the `connect` callable, before the folder is even looked at, so a base install names the extra rather than a path. `CloudDataFetcher` is the exception — it builds a live `SemanticLayerClient` in `__init__`, so that is its point of use.

`doctor.py` reports a missing extra as its own `CheckResult` before the provider chain runs and skips `_DOWNSTREAM_CHECKS[provider]`; otherwise every connectivity check fails with a remediation pointing at the wrong problem. Its last check, `check_inference_toolchain`, is the one that is not about a provider: it compiles a squared-sum gradient through pytensor's C backend in `FAST_RUN`, because issue #115 showed a machine on which `doctor` passed, `serve` started, and the first NUTS fit died in the compiler (`'vector' file not found` from a broken macOS Command Line Tools install that a plain `clang++` compile does not reveal). Fail carries the platform's reinstall recipe; an empty `cxx` warns rather than fails, since pytensor's Python backend is correct and slow. Memoized per process so the suite's many `run_doctor` calls compile once.

### `BaseDataFetcher` (ABC)

All fetchers implement:
```python
def fetch_metric(self, metric_name: str, start_date: str, end_date: str,
                 grain: str = "day", kind: str = "flow") -> pd.DataFrame
```
Returns a DataFrame with columns `["date", metric_name]`, sorted by date, no NaNs, with **period-start** date labels at the requested grain (day midnight, week Monday, month 1st).

**Every provider reaches that shape through the same two module-level helpers** — this is a contract, not a convention, and it is enforced in one place because the alternative was tried and failed (roadmap C1/C2, fixed):

- `_to_naive_dates(df, metric_name)` parses `date` and **drops any timezone**, keeping the wall-clock label. It must run first: `floor_period` normalizes but *preserves* tzinfo, so a tz-aware midnight satisfies every period-start check and then matches nothing against the tz-naive spine. That path used to return a full spine of zeros, silently, and snapshot them. The zone is dropped rather than converted — a row labelled midnight `+09:00` means that calendar date, and converting through UTC moves it back a day.
- `_align_to_spine(df, metric_name, grain, kind, start, end, value_col)` reindexes onto the spine of whole periods inside the window and fills by `kind`. **A `rate` is never filled and, since roadmap 1.11, never refused either**: its missing periods stay `NaN` (undefined) and are warned about by name. The refusal was the right judgement attached to the wrong remedy — a metric whose denominator is legitimately zero in a few periods took its whole tree down. Nothing is invented either way; the difference is that the metric can be served. This boundary cannot tell an undefined period from an unloaded one, so `loading.report_undefined_periods` classifies them after the fetch, where the denominator's series is in hand. Partial edge periods are dropped, and the three edges are treated differently on purpose:

  | Gap position | `flow` | `stock` | `rate` |
  |---|---|---|---|
  | **Leading** (before the source's first row) | fill `0` + **warning naming the invented periods** | raise (nothing to forward-fill from) | raise |
  | **Interior** | fill `0` + warning | forward-fill + warning | raise |
  | **Trailing** | trim | trim | trim |

  Rows that *all* miss the spine raise (a query ignoring its bound window); *no rows at all* keeps the full fill for flows, since an all-quiet window is a legitimate flow series — and that case draws **no** leading warning. It draws its own (`returned no rows for [start, end]`), from `_align_to_spine` itself, and the frame carries `attrs["source_rows"]` (`data_fetch.SOURCE_ROWS`) — the rows the source returned before anything was filled. Until grill 2026-10-05 H3 the policy read "the provider that knows the result was empty says so itself", and only `LocalDataFetcher` did: `DbtDataFetcher` (so `dbt` and `duckdb`), `cloud` and `warehouse` filled a window that missed the data with zeros in silence, and the tree loaded flat with `/health: ok`. One series cannot tell an all-quiet window from a missed one; `loading.fetch_all_metrics` can, across the tree, and `loading.refuse_empty_window` raises `NoDataInWindow` when **every** fetched metric reports `source_rows == 0` (a metric whose frame carries no count — the mock — stands the check down). `doctor` fetches metric by metric and does not go through `fetch_all_metrics`; it can call `refuse_empty_window` with its own counts. A snapshot hit re-aligns stored rows, so its count is the stored spine's, not zero: an all-empty load is refused the first time and its zero-filled snapshots are on disk for the second (`snapshots.py` should not store a frame whose `source_rows` is 0).

  **The leading warning is the recent half of the same defect the interior one guards** (previously silent). A metric that started partway into the window — a product launched in March, a channel switched on in week 3 — trains on a run of fabricated zeros, so the fit sees a manufactured level shift *and* a manufactured trend on a node RCA will happily rank as a cause. The warning names the fabricated periods and the source's actual first row, and points at a later `--start-date`.

  **Leading gaps are filled rather than trimmed, unlike trailing ones**, even though the arguments rhyme, because the two edges cost different things downstream. Trailing trim shortens a series by an ETL lag — days — whereas a flow that genuinely was all-quiet before it started is a legitimate series that trimming would silently discard. More decisively: per-grain frames are assembled by **inner** join (`build_grained`), so trimming one node's leading run would delete those periods for *every* metric at that grain and narrow the windows `_validate_coverage` accepts tree-wide — a whole tree losing January because one node launched in March is a larger and stranger failure than the one being fixed. Narrowing only the late node's own window is the honest version and needs a per-metric window the frames do not carry yet; until then the warning names exactly which periods are invented.

Label policy stays per-provider on purpose: the warehouse fetcher **errors** on a misaligned label because the SQL author owns the aggregation, while the semantic-layer fetchers **floor with a warning** via `_floor_labels` because a dbt project may legitimately use non-Monday weeks.

A second, non-abstract method backs dimensional slicing:
```python
def fetch_metric_sliced(self, metric_name: str, dimension_source: str,
                        start_date: str, end_date: str,
                        grain: str = "day", kind: str = "flow") -> pd.DataFrame
```
Returns **long format** `["date", "slice", "value"]` — one row per (period, dimension value), NULL dimension values mapped to `"__null__"`. The base implementation raises the typed `SliceNotSupported` (API → 422 naming the provider); `local`/`cloud` implement it by appending `dimension_source` to the existing time-grain `group_by` and reshaping via `_sliced_long`; the warehouse provider does not support it yet; `SnapshotFetcher` passes it through uncached (sliced snapshot persistence deferred). Sliced frames are analysis-time only — they never enter `GrainedData` or the fit path.

A third, non-abstract method backs history discovery (roadmap 1.10):
```python
def earliest_date(self, metric_name: str, grain: str = "day") -> Optional[str]
```
A **capability, not a contract**: the earliest period-start the source has, or `None` when the provider can't answer — and implementations never raise (log + `None`). Mock returns its `_EPOCH` (`2020-01-01`); warehouse wraps the metric's own SQL in `SELECT MIN(date) FROM (…)` bound over an effectively unbounded window; local runs `mf query --order <grain dim> --limit 1`; cloud queries the SDK with `order_by`/`limit=1`; `SnapshotFetcher` passes through with a belt-and-braces try/except (a snapshot-only deployment has no SDK and must simply not know). Consumed by `lifespan`'s background `_discover_earliest` task, which fills `app.state.earliest` metric by metric off the startup path (one provider round-trip per metric would roughly double cold boot; `/meta` reports whatever has arrived) and is cancelled-and-awaited on shutdown, and by the doctor's **history headroom** check, which probes synchronously through the same fetcher as fit readiness.

### `MockDataFetcher`
Constructed with an optional metric DAG (`MockDataFetcher(dag=parser.dag)`). With a DAG, series are generated in topological order **at each node's declared grain** so they respect the tree: formula nodes satisfy their formula against parents aggregated to the node's grain plus ~2% noise, probabilistic nodes are a coefficient-weighted sum of aligned parents (lag-shifted when `lags` is set) plus ~5% noise, and roots are random walks with weekly seasonality on their native period spine.

Generation is **kind-aware** (C11). A `kind: rate` root is drawn on a rate's scale by `_mock_rate_scale` — a share in (0,1), or a per-unit magnitude when the name looks like a duration/average/`_per_` — with a damped walk and a clip to its band, because an undamped walk drifts a share negative over a long window. Without this, a rate leaf was drawn from the same `uniform(50, 5000)` as an impression count and a funnel of `count × rate` identities compounded once per level (10²⁵ on the reference tree). Coefficients come from `_mock_coef`, which reads the **per-parent** prior first and falls back to `coefficient` then `uniform(0.1, 0.5)`, mapping `Normal` → `mu` (so a declared *negative* edge is generated negative) and `HalfNormal` → its mean; previously every parent shared `coefficient`'s `mu` and no coefficient could be negative, so a correct `expected_signs: negative` always warned. A probabilistic node whose own `kind` is `rate` sums coefficient-weighted parent **deviations** around a rate-scaled level and rescales the composite by a positive scalar (signs and per-parent shares preserved), rather than `sum(coef × parent)` which would put a conversion rate on its regressors' scale. **Flows and stocks are unchanged**, which is what keeps all-flow trees byte-identical. Finer rate parents resample by per-period mean (mock-only convenience). Without a DAG (or for names not in it), falls back to an independent random walk at the requested grain. Seeded per metric name — deterministic across calls; all-day trees are byte-identical to the pre-grain generator (pinned by golden tests). Per-metric series per window are cached.

Mock slicing (`fetch_metric_sliced`): slice shares are smooth **date-anchored** seeded curves per `(dimension, slice)` — identical across metrics and fetch windows, which is what makes a mock rate's weighted blend reconcile *exactly* against its weight metric's slices (rate slices deviate around the blended rate, orthogonalized against the shares). A slice fetch first looks for a cached `_tree_data` window covering the request and splits *those* numbers (the covering-cache path), so sub-window slice fetches reconcile exactly against the served startup data.

### `WarehouseDataFetcher`
Runs each metric's own `sql` against Databricks SQL. The SQL owns the aggregation to the declared grain (one row per period, period-start labels — misaligned labels **error** here rather than being floored, unlike the semantic-layer providers). Spine, trim and gap-fill are the shared `_align_to_spine` contract above; this fetcher is where those rules were first worked out, which is why its docstring carries the reasoning.

### `LocalDataFetcher`
Invokes `mf query --metrics <name> --group-by metric_time__<grain> --start-time ... --end-time ... --csv <tmpfile>` as a subprocess. `project_path` becomes the working directory. Raises `RuntimeError` on non-zero exit code or OS errors (e.g., path not found), and `MissingProviderExtra` when `mf` is not on `PATH` — a `PATH` check rather than an import check, because `uv tool install dbt-metricflow` satisfies this provider just as well as the `dbt` extra.

A metric matching **no rows** is not an error here. `mf` writes a zero-byte file — not even a header — and `pd.read_csv` raises `EmptyDataError`, so `_run_mf_query` catches it and synthesizes the empty frame with the columns the callers expect (from `group_by` plus the metric name). That is a fix, not a special case: `_align_to_spine` has always specified the behavior ("a source returning no rows at all keeps the full fill for flows"), and every other provider reaches it because their drivers return an empty result *with* its schema. Only the CSV round-trip loses the columns. The warning for it is `_align_to_spine`'s, shared by every provider (H3, above); `_run_mf_query` logs only the mechanism at INFO, which is also the one line a sliced `mf` fetch gets.

### `CloudDataFetcher`
Uses the `dbtsl.SemanticLayerClient` sync API; the Arrow result is converted to pandas and the `metric_time__<grain>` column renamed to `date`.

The correlated jaffle-shop dataset used by tests lives in `tests/synthetic.py` (`generate_mock_data`), not in production code.

### `snapshots.py` — `SnapshotStore` + `SnapshotFetcher`

A read-through cache **at the `BaseDataFetcher` boundary**: `SnapshotFetcher` wraps the real fetcher; a hit returns the stored frame without touching the provider, a miss fetches, writes, and returns. One parquet file per `(metric, grain, kind, window)` plus a human-facing `manifest.json` (provider class, fetched_at, rows, **`definition_sha`**). That last field is roadmap C16: the filename keys on the *window*, and the per-metric `sql:`/`bind:` block that actually determines the values was in neither the name nor the record, so editing a query to exclude refunds and restarting served the pre-edit numbers forever — while `query_provenance`, delegated straight through, displayed the *new* statement beside them. `definition_sha` is compared on read and a mismatch warns and refetches, so a hit can only be served when the statement that would be shown is the statement that produced it. It fingerprints the definition itself (window-independent, which the sliced path requires) rather than `query_provenance`, whose dbt output is generated per window and would turn every hit into a miss. Records written before the field existed are **served with one warning per file** naming `BREAKDOWN_REFRESH=1` — refusing them would break every committed snapshot dir and every snapshot-only deployment, which have no provider to refetch from; the sin in C16 was the silence, not the serving. Wiring lives in `loading.wrap_snapshots`, called by `api/main.py`'s `load_tree` after `loading.build_fetcher`: mock is never wrapped; directory = `BREAKDOWN_SNAPSHOT_DIR` (`"off"` disables) or tree-adjacent `.breakdown/snapshots`; `BREAKDOWN_REFRESH=1` skips reads but still writes (one forced refetch pass). Failure-soft by design: an unwritable directory logs one warning and serves uncached (`/config` is read-only in the container, so `compose.yaml` mounts `./snapshots` and points `BREAKDOWN_SNAPSHOT_DIR` at it). Snapshots capture the **normalized** post-gap-fill frame, so what refits is byte-identical to what was originally served — and a tree whose metrics all have snapshots boots with the warehouse down. The doctor deliberately bypasses snapshots (it constructs raw fetchers) — its job is proving the provider path.

---

`local` is **superseded but not deprecated** (roadmap 2.13). It hands a metric
name to MetricFlow, which plans the SQL, so it serves what `dbt_sql.py` refuses
rather than approximates — cumulative metrics, offset windows, non-decomposable
aggregations, conversion metrics, `non_additive_dimension`. That gap is real
(2 of 24 and 8 of 86 metrics on two real projects), so there is no blanket
deprecation warning: `doctor._check_local_migration` runs the bridge against
the specific tree and either clears it to move or names the metrics that need
MetricFlow. Do not add a general warning without closing the gap first.

## `dbt_bridge.py`

Translates a dbt project's own `target/semantic_manifest.json` — written by
plain `dbt parse` on **dbt Core**, with no dbt Cloud, SL credential or plan tier
— into `BindingSpec` objects (roadmap 2.10). `translate(manifest)` returns a
`BridgeResult` of `bindings`, `formulas`, `skipped`, plus inferred `grains` and
`kinds`.

**The manifest models are in tree** (`dbt_manifest.py`), so the `dbt-bridge`
extra depends on nothing from dbt Labs. It used to parse with
`metricflow_semantic_interfaces`, which ships inside the `metricflow` wheel —
twelve transitive packages and a `<3.15` Python ceiling for one `parse_obj`
call. The manifest is a *resolved* JSON artifact (dbt has already expanded every
`ref()`, default and Jinja expression), so reading it is parsing a versioned
document, not reimplementing dbt's parser — a different thing from what
Sidemantic does with source YAML, and the reason this trade is defensible where
that one was not.

`metricflow` stays in the **dev group** as a differential oracle:
`tests/test_dbt_manifest.py` parses the same fixtures both ways and asserts every
field the bridge consumes agrees, plus that our reading survives MSI's own
normalisation. Schema drift fails a test instead of reaching a user. Never make
it a runtime dependency again without deleting that reasoning first.

⚠️ Unknown keys are **ignored**, which is exactly how the older
`dbt_semantic_interfaces` returned every new-spec metric with no aggregation
while validating cleanly. That is safe here *only* because `_translate_simple`
hard-fails when a metric resolves to neither `measure` nor
`metric_aggregation_params`, and every unknown aggregation and metric type is
reported rather than defaulted. The models cannot catch that class of drift;
the refusals must.

Both manifest shapes are supported and must stay so: the **classic** spec puts
the aggregation on a `measure` the metric points at, while the **new spec** (and
Fusion) drops the measure layer and puts it inline on
`type_params.metric_aggregation_params`, with the aggregated column mirrored on
`type_params.expr`. A metric resolving to neither is reported, not defaulted.
Note `is_private` — dbt's marker for metrics auto-created during the new-spec
migration — lives on `type_params`, not on the metric.

`ratio` and `derived` metrics become **formula candidates, not bindings**: a
MetricFlow ratio references two other *metrics*, so it maps onto a formula edge
whose parents carry their own bindings, which is both more faithful and exactly
the "fetch numerator and denominator separately" that ratio decomposition needs.
Candidate formulas are checked against breakdown's own `validate_formula` before
being accepted, because MetricFlow `expr` is raw SQL and breakdown formulas are
arithmetic over metric names — `mrr / nullif(subs, 0)` is a real example that
does not translate, and dropping the null guard would change behaviour at zero.

Everything untranslatable lands in `skipped` with a reason naming the construct
rather than raising, so one run reports every problem: aggregations with no
additive decomposition (`min`/`max`/`median`/`percentile`), `cumulative` and
`conversion` metrics, `non_additive_dimension` (its MIN/MAX filter is applied
per grain window, so it is query-grain-dependent), offset inputs, models with no
primary entity (nothing to assert the grain against), and granularities coarser
than `month`.

**`join_to_timespine` and `fill_nulls_with` are refused, and that refusal is a
fix rather than a limitation** (roadmap C15). Until 2026-08-12 the manifest
models didn't declare these fields — nor `filter` — and `_Node` sets
`extra: "ignore"`, so a filtered dbt metric translated into a *filterless*
`BindingSpec`, never appeared in `skipped`, and served the whole relation under
the governed metric's name, with `doctor` green because the grain assertion sees
one row per grain key either way.

Three things about the check are easy to get wrong and are pinned by tests:

- **`fill_nulls_with: 0` is falsy.** A truthiness test would let through the
  single most common value; the check is `is not None`.
- **An empty filter intersection is truthy.** `{"where_filters": []}` is a legal
  serialisation of *no filter* and a Pydantic model is truthy whatever it holds,
  so refusal keys on a non-empty predicate, not on the object.
- **dbt writes these in four places** — `metric.filter`, `type_params`, the
  measure input, and each metric input — depending on spec version and whether
  the manifest has been through dbt's flattening transform (which merges a
  measure input's filter up onto `metric.filter` while leaving the input
  carrying it). All four are checked; checking one is how the defect survived.

### Filter resolution (roadmap 2.17)

Filters are no longer refused wholesale. `_resolve_filters` turns a metric's
`filter:` into `BindingSpec.where`, and the invariant that makes that safe is
the whole design: **total resolution or skip.** Every predicate of every filter
a metric carries resolves to a column on that metric's own relation, or the
metric stays in `skipped` exactly where C15 left it. No partial translation, no
best effort, no dropped conjunct — so this is a strict superset of the refusing
behaviour, whose only failure mode is refusal.

⚠️ **`where_sql_template` is Jinja, not SQL.** dbt writes
`{{ Dimension('order__is_food_order') }} = true`, and `order__` is an *entity
link*, not a table alias: MetricFlow resolves it through the semantic graph into
either a column on the measure's own relation or a **join**, and which one it is
cannot be read off the string. That is why this is a resolver rather than a
field assignment, and why the field alone was the small part of the item.

`_resolve_predicate` works by substitution-then-verification, which is stricter
than it may look:

1. Every `{{ … }}` must be a plain `Dimension('<ref>')` with one string
   argument. A `TimeDimension`, `Entity`, `Metric`, or a `.grain('week')` call
   is quoted back in the skip reason.
2. `<ref>` resolves only through the model's **own primary entity**
   (`order__region`) or unlinked (`region`), and only to a **categorical**
   dimension. A foreign entity link is refused by name; so is a time dimension,
   because MetricFlow renders those at a declared granularity and whether it
   truncates here can only be *verified* ([2.14](../../knowledge/roadmap.md)),
   not reasoned about.
3. Each reference becomes a `bd_where_ref_N` placeholder, the text is parsed in
   the **target dialect**, and then **every `exp.Column` in the tree must be one
   of those placeholders**. This is what makes "total resolution" literal: a
   legacy raw-SQL predicate (`amount > 0`) is refused rather than qualified
   against the fact relation and hoped for, because the name a filter is written
   with need not be the column MetricFlow resolves it to.
4. A subquery, set operation or second statement refuses the metric.
5. A dimension whose `expr` is an expression (`is_paid: paid_at IS NOT NULL`) is
   spliced in **parenthesised**. sqlglot generates from the tree and adds no
   parentheses of its own, so `<ref> = TRUE` would otherwise become
   `NOT paid_at IS NULL = TRUE` — a different expression.

`translate(manifest, dialect)` therefore takes a dialect, and
`fetcher_from_project` resolves the profile *before* bridging so it has one.
A filter on a `ratio` or `derived` metric stays refused, and not for want of
machinery: those become formula edges over metrics referenced **by name**, and a
name carries no scope, so the edge would be over the unfiltered metric. That is
a modelling change, not a SQL change.

**`where` is the first import-only field.** §4.1 of the connectivity design
admits a new binding field only when `sql:` genuinely cannot express the thing;
`bind.sql` expresses every hand-written filter, so a `where:` an author could
write would be pure convenience. But the *importer* has no `sql:` escape hatch —
composing a SELECT around a manifest predicate means rendering the Jinja anyway,
and then the predicate is hidden inside a subquery where `doctor` cannot see it.
So the line moved from *which fields exist* to *which fields an author may
write*, under a rule with teeth: **an import-only field must be fully derivable
from the source artifact with no information from the author.** The moment one
needs a hint, an override or a disambiguation it is an authoring field again and
faces the stop rule in full. `MetricDefinition.check_bind` enforces it — manifest
bindings are constructed directly and never pass through YAML, so a `where`
arriving on a `MetricDefinition` was written by hand and is a parse error naming
`bind.sql`.

Ships in the `dbt-bridge` extra (`metricflow`, `sqlglot`) — deliberately *not*
the `dbt` extra, since it needs neither dbt-core, an adapter, nor the `mf`
binary. The `dbt` extra's `dbt-metricflow` floor is `>=0.13.0` precisely so the
two can coexist: 0.10.1 pinned `metricflow==0.208.1`, which predates MSI.

## `dbt_sql.py`

Compiles a `BindingSpec` into the one query the engine ever asks for:
`build_query(bind, grain=…, start_date=…, end_date=…, dialect=…, dimension=…, selection=…)`
returns dialect SQL selecting `[date, value]`, or `[date, slice, value]` when a
dimension is named. `build_grain_assertion(bind)` returns the fan-out check.
sqlglot does the dialect transpilation; `dialect_for_adapter` maps a dbt adapter
type onto a sqlglot dialect and warns (rather than guessing) on an unknown one.

Three details are load-bearing, and all three are pinned by tests that **execute
the generated SQL against DuckDB** rather than matching strings — a builder that
emits plausible SQL with the wrong bound is exactly the failure class the engine
exists to avoid:

- **Weeks are forced to ISO Monday per dialect.** `DATE_TRUNC('week', …)` is
  Monday on DuckDB/Postgres and Spark's `TRUNC(…, 'WEEK')` is too, but BigQuery
  defaults `WEEK` to *Sunday* and Snowflake honours the session's `WEEK_START`.
  Either would shift every bucket's composition by up to six days while still
  producing exactly one label per week, so nothing downstream could detect it —
  and `grains.floor_period` would relabel the bucket to the previous Monday,
  landing it on the spine and hiding the shift completely. So BigQuery gets
  `ISOWEEK` and Snowflake a `DAYOFWEEKISO` offset, both session-independent.
- **BigQuery reverses `DATE_TRUNC`'s arguments, so *every* grain needs an
  override — not just the ones whose date part differs.** Its signature is
  `DATE_TRUNC(date_expression, date_part)`, with the part a bare keyword rather
  than a quoted string: the mirror of everyone else's `DATE_TRUNC('PART', expr)`.
  Because `_parse_dialect` reads in the **target** dialect, sqlglot never
  rewrote the portable form, so day and month grain emitted
  `DATE_TRUNC('DAY', col)` and BigQuery rejected the whole query with *"No
  matching signature for function DATE_TRUNC"*. Week worked only because its
  ISOWEEK override happened to be written the right way round. `_TRUNC_OVERRIDES`
  now spells out `day`, `week` and `month` for BigQuery.

  **The `CAST(… AS DATE)` in those overrides is load-bearing.** BigQuery's
  `DATE_TRUNC` takes a DATE; a TIMESTAMP needs `TIMESTAMP_TRUNC` and a DATETIME
  `DATETIME_TRUNC` — and a dbt `agg_time_dimension` is very often a TIMESTAMP, so
  the week override was wrong for the common case too. Picking the right function
  would need the column's SQL type, which nothing on this path has
  (`BindingSpec.time_column` is a bare string, the manifest's time dimension
  carries a granularity but no data type, and the value may be an arbitrary
  `expr` rather than a column name). The cast is correct for DATE, TIMESTAMP and
  DATETIME alike and needs nothing we don't have. It is free of both costs one
  might fear: partition pruning is unaffected, because the window predicates
  compare the **raw** column and not this expression; and UTC is the reference
  zone either way, since BigQuery's TIMESTAMP→DATE cast and `TIMESTAMP_TRUNC`
  both default to UTC, so no bucket differs from the type-aware form. Tests pin
  the argument order, the cast, every builder that truncates, and that the cast
  stays out of the window predicates.
- **The window bound is half-open on `end + 1 day`.** breakdown windows are
  inclusive, but `<= end_date` against a *timestamp* column drops everything
  after midnight on the last day — roughly 1/31 of a monthly figure, silently.
- **`agg: count` emits `COUNT(measure)`, never `COUNT(*)`.** MetricFlow's
  `count` is null-guarded (it desugars to `SUM(CASE WHEN x IS NOT NULL …)`), and
  `COUNT(x)` is exactly that. `COUNT(*)` would include rows the source excludes.

`agg: ratio` divides two separately-aggregated measures with a `NULLIF` guard,
so a zero denominator stays NULL and reaches `_align_to_spine`, which leaves the
period **undefined** rather than inventing a zero (roadmap 1.11 — it used to
refuse the whole series). `agg: last` raises
`UnsupportedBinding`: a stock's per-period last snapshot needs a window function
and, with an entity, the stock-and-flow treatment of the design doc §8 — so it
is refused rather than approximated, with `bind.sql` as the escape hatch.

Joins are many-to-one only and emitted as `LEFT JOIN`, so fan-out is
definitionally impossible; `build_grain_assertion` proves the claim by comparing
`COUNT(*)` against `COUNT(DISTINCT grain_key)`.

**`bind.where` is applied by `_bounded`, and every builder routes through it**
(roadmap 2.17). `_windowed` adds the window bounds, `_filtered` adds the
predicates, `_bounded` is both — and `build_query`, `build_resolved_slice_query`,
`build_entity_flow_query`, `build_multivalue_assertion` and
`build_grain_assertion` all call it. That is deliberate structure rather than
five remembered call sites: a filter applied to the total query but not to the
sliced one produces slices that do not sum, which the slicing maths reads as an
unexplained residual — a wrong *finding* rather than a wrong number, and harder
to spot than either. If you add a builder, route it through `_bounded`.

`_where_predicates` compiles the predicate through sqlglot's AST and never
pastes it as text, for two independent reasons. **Qualification:** `build_query`
LEFT JOINs a dimension table when a slice is requested, so an unqualified
`region` is ambiguous against `bd_dim.region` and resolves differently — or
errors — per warehouse; walking `exp.Column` and setting the fact alias is the
only fix, which is the same reason `_qualified` refuses to prefix anything that
is not a lone identifier. **Dialect:** the stored predicate is parsed in the
*target* dialect, the same discipline that closed the Spark `trunc` and quoted
`"date"` bugs. A predicate that does not parse, or that carries a subquery, set
operation or second statement, raises `UnsupportedBinding` here too — the bridge
already refused such a metric at import, and this is the same rule at the
builder for a binding that arrived some other way.

`build_filter_probe` is the one builder that deliberately **does not** apply the
predicate: it emits `COUNT(*)` against
`SUM(CASE WHEN <predicate> THEN 1 ELSE 0 END)` over the window, so `doctor` can
measure it. `CASE WHEN` matches `WHERE`'s three-valued semantics exactly — a
NULL predicate falls to `ELSE 0` — and `SUM` over an empty window is NULL rather
than 0, which the provider reports as "no rows here" rather than as
"everything dropped".

## `dbt_provider.py`

The `dbt` provider. Joins the three preceding pieces — manifest → binding → SQL
— to a connection resolved from the project's **own `profiles.yml`**, so the
practitioner supplies no new credentials. `fetcher_from_project(path, target=…,
profiles_dir=…, overrides=…)` is the entry point; `_build_fetcher` calls it for
`provider.type == "dbt"`.

It lives outside `data_fetch.py` on purpose: `dbt_sql` and `dbt_bridge` both
import from there, so a fetcher in `data_fetch` would close an import cycle.
`SnapshotFetcher` in `snapshots.py` is the same shape.

`connect` is a **zero-argument callable**, not a live connection, so the fetcher
constructs without touching the warehouse — a tree whose metrics all have
snapshots has to boot with the warehouse down, the same rule `LocalDataFetcher`
follows for `mf`.

**The `duckdb` provider is this fetcher too** (roadmap 2.2, the CSV / Parquet
on-ramp). `fetcher_from_data_dir(data_dir, bindings)` beside
`fetcher_from_project` builds a `DbtDataFetcher` whose binding set is the
tree's own `bind:` blocks (keyed by node name — `provider_query_name` lists
`duckdb` as name-keyed, since there is no manifest to reconcile `source`
against) and whose `connect` is `DataDir.connect` (`open_data_dir` is the
same call as a function): import `duckdb` at the point
of use, open an in-memory connection, `CREATE VIEW "<stem>"` over
`read_csv_auto` / `read_parquet` for every file `list_data_files` returns.
That listing refuses a missing folder, an empty one and a stem collision by
name. No new fetcher class, deliberately: the grain claim, declared
dimensions, `agg: ratio` and the provenance surface are all this class's, and a
second class would be the "same policy, one file over" defect the four rules
name. `DbtDataFetcher` itself depends on no dbt artifact — `bridge_project` is
called only inside `fetcher_from_project`. Two policies follow from the files
being the artifact: the parser requires `bind:` on every fetched node under
`duckdb` and refuses a legacy top-level `sql` with the pointer at `bind.sql`
(`MetricTreeConfig.check_duckdb_nodes_are_bound`), and `loading.wrap_snapshots`
never wraps this provider, because a snapshot keyed without a content hash
would freeze an edited CSV silently (rule 1). `loading.resolve_data_dir` is the
one place a relative `data_dir` is anchored to the tree file; `build_fetcher`
takes `tree_path` for it, and `load_tree`, `check_fit_readiness`,
`check_snapshots` and `check_duckdb` all pass theirs.

**What a folder has that a warehouse does not lives on `dbt_provider.DataDir`**
(grill 2026-10-05), and reaches the fetcher as three callables rather than a
subclass: `connect`, `changed_files` and `explain_error`. `DataDir.connect`
does four things in an order that matters:

1. **Fingerprints** every file (`size`, `mtime_ns`) before reading any, on the
   first connect only, so a reconnect cannot re-baseline against a file the
   loaded totals never saw (M9).
2. **Pins UTC** with `SET GLOBAL TimeZone` (`_pin_utc`; H4), then **confines**
   the connection: `allowed_directories = [data_dir]`, then
   `enable_external_access = false` (M10). `GLOBAL` is load-bearing:
   `DbtDataFetcher._cursor` calls `con.cursor()`, which in DuckDB's Python
   client is a new session inheriting only global settings, so a plain `SET`
   pins a connection nothing queries through. `_connect_duckdb` (the `dbt`
   provider's DuckDB target) pins the zone the same way.
3. **Settles each time column's date format** (`_time_column_plan`; H2) and
   creates one view per file, the stem quoted by `_sql_identifier` so a file
   named `a"b.csv` cannot end the identifier early.
4. **Locks the configuration** last, so tree SQL cannot undo step 2.

`provider.allow_external_access: true` skips the confinement and the lock and
logs a warning when the fetcher is built; the parser refuses the setting on any
other provider type. DuckDB's own refusal ("file system operations are disabled
by configuration") is reworded by `DataDir.explain_error` into
`OutsideDataDir`, naming the folder and the opt-out.

**Ambiguous dates are detected from the raw text, not the sniffed type.**
`read_csv_auto` picks a date format by trying candidates on a sample, and for
`01/01/2025 … 12/01/2025` both orders parse every row; it chose day-first and
reported the column as `DATE`, which says nothing about the guess. So each
governed column is re-read with `all_varchar = true` and every value that
begins like a numeric date with the year last gives up its first two fields:
the column is ambiguous when neither field ever exceeds 12, or when the year
has fewer than four digits. Year-first text is never ambiguous; a column its
own values settle is left to DuckDB; Parquet is typed at rest. An ambiguous
column with no declared `bind.date_format` raises `AmbiguousDateFormat` with
the file, the column, a sample and the YAML line; a declared one is read as
`VARCHAR` (`types = {col: 'VARCHAR'}`), validated once over the whole file
(`DateFormatMismatch` names a value that does not parse) and parsed in the view
by `strptime`, which raises on a later bad row rather than nulling it. The
governed column is the binding's `time_column` when it is a plain identifier,
in every file the binding reads (`relation`, or the tables sqlglot finds in
`bind.sql`). A time expression or a renamed column cannot be traced, so every
other date-typed column of a file some binding reads is scanned too and
**warned** about when ambiguous — warned, not refused, because no binding is
known to use it.

**A changed file refuses the analysis-time reads.** `tree.data` is the
boot-time fetch, and the views re-read the files on every query, so after a
rewrite the slices describe a different file from the totals and the
reconciliation blamed the dimension. `DbtDataFetcher.changed_files()` (default
`[]` on `BaseDataFetcher`) reports the files whose fingerprint moved, and
`fetch_metric_sliced` / `fetch_entity_flows` raise `DataFilesChanged` — a
`ValueError`, so the slice route's existing 422 mapping carries the sentence —
naming the file and telling the reader to restart. Deliberately coarse (any
loaded file, not only the ones this metric reads) and deliberately not a
reload: a reload would move the totals under every cached fit.

**Stems are quoted for the author; columns are not.** `fetcher_from_data_dir`
lists the folder, failure-soft, and `_quoted_file_relations` rewrites every
`relation` (and dimension `join`, and `entity_grain.relation`) that equals a
stem exactly into a quoted identifier, so `orders-2025` and `Orders Export`
bind as written. `BindingSpec.check_relation_is_a_reference` therefore no
longer refuses whitespace alone: a quoted identifier passes, `;` or
whitespace-plus-SQL is refused as before, and an unquoted spaced name is left
to `MetricTreeConfig.check_relation_names`, which allows it under `duckdb` and
refuses it elsewhere. Column fields are SQL expressions and cannot be quoted
blindly, so an unquoted words-with-spaces value with no word operator in it is
refused at parse (`_refuse_unquoted_spaced_name`) with the quoted spelling, and
any `ParseError` that still reaches a `dbt_sql` builder is reworded by
`_readable_parse_errors` into an `UnsupportedBinding` that says what to quote.

**DuckDB buckets are DATEs.** `_TRUNC_OVERRIDES` casts every DuckDB truncation
to `DATE`: `DATE_TRUNC` on the `TIMESTAMPTZ` that `read_csv_auto` makes of a
`…Z` column returns a `TIMESTAMPTZ`, which the Python driver converts through
`pytz` (not installed with pandas 3 — the fetch died on an import) and which
followed the session zone. With the zone pinned the cast is the UTC date.

**Reserved slice labels are refused, not merged** (L1).
`data_fetch.label_slices` is the one place raw dimension values become labels,
used by `_sliced_long` and `DbtDataFetcher`; a real value spelled `__other__`
or `__null__` raises `ReservedSliceValue` (a `ValueError`) with
`reserved_slice_refusal`'s sentence. The SQL roll-up returns `bd_reserved` (the
reserved spelling found among *all* distinct values, kept or folded) so both
roll-up paths refuse on the same data, and `engine.slices._refuse_real_other`
is the backstop for a whole frame from a provider that labels its own.

`resolve_profile` reads `dbt_project.yml` for the `profile:` name, then that
profile's target from `profiles.yml` (searching `profiles_dir` →
`$DBT_PROFILES_DIR` → the project dir → `~/.dbt`). It renders `env_var()` and
**refuses any other Jinja** rather than passing a template through to a driver,
because `{{ var('x') }}` arriving as a literal password fails unreadably.
Connectors are one function per adapter (`bigquery`, `databricks`, `duckdb`,
`postgres`, `snowflake`), each importing its driver lazily and naming the package
to install — breakdown ships no warehouse drivers of its own beyond the
`databricks` and `bigquery` extras, since the driver a user needs is the one
their dbt adapter already depends on.

**`CONNECTORS` and `ADAPTER_DIALECTS` are separate maps, and the gap between
them is a real failure mode.** A dialect entry only means the *generator* emits
correct SQL for that warehouse; without a connector nothing can run it, and the
user is told to bind by hand and pick another provider. BigQuery sat in exactly
that gap from 2.10 until 2026-08-11 — correct SQL, including the ISOWEEK week
override, with no way to execute it — which pushed BigQuery shops onto `local`
and its `mf` subprocess. Redshift, Spark, Trino, Athena and ClickHouse are still
there. When adding one, add both halves or say which is missing.

BigQuery is the one adapter whose credential is selected by a profile `method`
rather than carried in fixed fields: `oauth` leaves `credentials=None` so the
driver finds Application Default Credentials itself, and the two service-account
methods differ only in whether the key is a path or inline. An unrecognized
method raises instead of falling back to ADC — quietly authenticating as
whoever the environment happens to be is worse than stopping. It connects
through `google.cloud.bigquery.dbapi` rather than the native client API so the
cursor satisfies `_frame` like every other connector; BigQuery populates
`cursor.description` from the result *schema*, so a zero-row result still
carries its columns and reaches `_align_to_spine` intact.

`fetch_metric_sliced` builds `[date, slice, value]` **directly** rather than via
`_sliced_long`, which finds its date column by looking for `metric_time` — a
MetricFlow name this provider never emits, because it names the column itself.

Slicing a **non-additive** binding logs why its slices will not sum: measured on
a real warehouse, `active_subscription_count` sliced by status gave 2,106
against an unsliced 2,069, because one subscription changing status inside a day
is counted once in the total and once per status. That is deduplication overlap
rather than an unexplained cause, and saying so is what keeps the slice panel
honest until roadmap 3.8 decomposes at the grain where the metric becomes a sum.

Both diagnostic queries — `build_grain_assertion` and
`build_multivalue_assertion` — take an optional window, and `doctor` passes its
probe window rather than scanning whole relations twice per metric. That makes
each a **sample**: fan-out and multi-valuedness are properties of the data, and
absence over seven days is not proof of absence, so the check result names the
dates it looked at (`_over`). Do not drop the label to tidy the output.

`check_grain(name)` runs the fan-out assertion; `check_filter(name)` returns
`(rows, kept)` for a filtered binding; `last_sql` records the statement behind
each number, which is the hook 2.11 reads.

**The grain claim runs post-filter** (2.17 §3.4). Fan-out is a property of the
relation, so filtering first is the *less* conservative check — and it is
conservative in the wrong direction: a `fct_order_lines` relation is one row per
order under `line_number = 1` and multi-row without it, so a pre-filter pass
would fail a binding whose every number is correct. The assertion protects the
aggregate this node computes, and that aggregate is the filtered one. What it
gives up (warning the author that the relation is unsafe if the filter is ever
widened) is covered by naming the predicate count in the check output; what it
structurally cannot catch (a mis-translated predicate still leaves one row per
grain key) is what `check_filter` is for.

**Entity-grain resolution (3.8 §4).** A binding with `entity_grain` slices
through `build_resolved_slice_query`, which collapses the relation to one row
per (entity, period) with a `ROW_NUMBER` window before grouping — so every
entity lands in exactly one slice and `Σ_g slices` is the distinct-entity count,
which *is* the metric. Proven numerically against DuckDB rather than asserted on
SQL strings: the naive slices come to 5 where the metric is 4, the resolved ones
to 4. `resolve: error` generates the plain query unchanged — it asserts
single-valuedness rather than correcting it, and `doctor`'s `entity grain
resolves` check is what holds the assertion to account via
`build_multivalue_assertion`. `slice_additivity` then answers `exact` rather
than `overlapping`, which is what stops the overlap warning and restores
contribution shares.

**Entity flows (3.8 §6).** `build_entity_flow_query` resolves each entity to one
slice per *window* and FULL OUTER JOINs the two sides, returning a transition
matrix `[reference_slice, analysis_slice, entities]`. `engine.slices.entity_flows`
classifies it: absent→g is new, g→absent is churned, g→g is retained, g₁→g₂ is
migration — and migration nets to exactly zero across slices, the same
reallocation property a rate's `mix_total` has. Absence is detected from the
joined key rather than a NULL slice, so an entity present with a NULL dimension
value stays distinguishable from one that was never there.

Two things the classification depends on, both learned by running it against a
real warehouse. **Never emit a quoted identifier as a column reference:**
`"date"` is an identifier on DuckDB and Postgres but a *string literal* on Spark
and BigQuery, so the outer SELECT returned a constant column of the word "date"
on Databricks — invisible locally, because DuckDB reads it the other way.
Internal projections use plain `bd_*` names and the public aliases are applied
once. And **presence only means membership if the relation is entity-per-period
grained**: on an event table an entity appears only where something happened to
it, so `entity_flows` reports `retention_share` and caveats below 5%.

This is a **diagnostic, not a decomposition**, and the code says so:
`reconciles_to_gap` is `False`, and the API attaches it best-effort so a failing
flow query can never cost the attribution. Flows are cached per
(metric, dimension, both windows) in `app.state.flow_cache` — they cannot share
the slice cache's key, which carries one window — and folded to the same
`top_k`/`values` as the attribution, since two panels disagreeing about which
slices exist reads worse than either alone. ⚠️ Folding both endpoints of a
movement would produce `__other__ → __other__`, which classifies as *retained* —
turning movement into stability, the opposite of the panel's purpose — so those
are re-tagged `__other_moved__` and stay migrations. Flows compare window-level *sets*,
and `mean_t |E_t|` is not `|∪_t E_t|`, so they do not reconcile to the
window-mean gap and must never be rendered as though they do.

`doctor`'s `check_dbt` walks the chain in the order failures actually cascade —
semantic manifest → dbt profile → warehouse connection → tree metrics bind →
declared dimensions exist → grain claims hold → filters narrow → entity grain
resolves → metric sql runs — skipping the rest rather than reporting the same
root cause six times. Everything after the connection is `_check_bindings`,
one function shared with `check_duckdb` (whose own chain is `data files` →
the same six): it takes any `DbtDataFetcher` and the provider type, so a
hand-written binding over a CSV is asserted by exactly the code that asserts
a manifest binding — copying the back half of `check_dbt` for the on-ramp
would have been the four rules' founding defect. The last step, `metric sql
runs`, fetches every metric over the probe window through the full fetch
path, because the grain claim selects only the key and a misspelt `measure`
survives every check before it. Three of those are worth their place: **declared dimensions** turns a failure
on the first *slice by* click into a startup failure (the same too-late class as
C12) — and it checks both halves: that the dimension's `source` is a key on the
binding, and, with one `fetch_metric_sliced` per declared dimension over the
probe window, that the sliced query *runs*. The key alone passed a binding
dimension whose `column:` the relation does not have, and `metric sql runs`
fetches only the unsliced series, so that typo used to reach the first slice
request (grill 2026-10-05 M7); **grain claims** is the check no other semantic layer makes, since
MetricFlow and Cube accept declared relationships on trust; and **filters
narrow** (2.17 §8.2) is the same idea applied to an imported predicate —
`0 < kept < rows` proves the filter is live on *this* warehouse in *this*
dialect against *these* columns.

`filters narrow` is the reason `CheckResult` grew a fourth status. `kept == 0`
fails (an empty or all-zero series, the signature of a dialect-hostile
predicate) and a query error fails with the predicate quoted, but `kept == rows`
is genuinely ambiguous: either a vacuous filter over a seven-day probe window,
which must not block a correct tree, or a constant-true predicate, which is
C15's defect through a new door and must not read as clean. So it **warns** —
printed `[WARN]`, counted separately, and *not* reflected in the exit code,
which gates CI and deploys. Use `CheckResult.warn` only where both halves of
that are true; a warning nobody can act on is how a real one gets scrolled past.

`BaseDataFetcher.query_provenance(metric, dimension=None, *, grain, start_date,
end_date)` is the 2.11 surface, served by `GET /metrics/{name}/query`. It takes
the window because provenance must not depend on whether a fetch happened to run
in *this* process: a snapshot hit serves the number without executing anything,
and reporting "no query" there understates how defensible the number is, since
the binding still determines it exactly. `warehouse` returns the author's own
`sql`; `dbt` returns what ran, else generates for the loaded window and flags
`executed: false`; `SnapshotFetcher` delegates. `None` is a legitimate answer —
`mock` synthesizes and the semantic-layer providers never see SQL — so the
endpoint returns the provider's reason rather than an error.

**`provider_query_name`** (in `data_fetch.py`) replaced a ternary duplicated at
three call sites — startup fetch, sliced fetch, and doctor's fit-readiness check
— which had to be edited in all three to add a provider. Missing one shipped a
provider that worked at startup and failed on slice.

## `engine/model.py`

### `fit_metric(dag, data, target, draws=NUTS_DRAWS, tune=NUTS_TUNE, inference_method="nuts", fit_end=None, chains=NUTS_CHAINS, random_seed=None, vi_iterations=ADVI_ITERATIONS) -> FitResult`

The single fitting entry point (stateless). `data` may be a `GrainedData` or a plain daily frame; the frame actually fitted is `ensure_grained(data).fit_frame(target, parents, grain)` — the target native at its own grain, finer flow/stock parents resampled up, aligned on whole periods — so `t`, lags, and seasonality periods are grain steps. `fit_end` keeps only whole periods that *end* on/before the cutoff (≡ `date < fit_end` for day grain). In normalized space the model is

```
y[t] = alpha + trend[t] + seasonal[t] + (X @ beta)[t] + (X_iv @ beta_intervention)[t] + eps[t]
trend[t] = trend[t-1] + N(0, sigma_trend^2), trend[-1] = 0;  seasonal = Fourier pairs (up to 2 harmonics per entry)
```

**How the level is computed depends on the sampler (roadmap S25); the model does not.** `_level_is_marginalized(inference_method, likelihood)` is the one dispatch point — by likelihood, not by node: `inference_method == "nuts" and likelihood == "gaussian"`. A node that declares another likelihood (roadmap S20, below) takes the explicit-latent path on every sampler.
- **NUTS: integrated out.** No `trend_z`, no observed node. `_kalman_local_level_loglik(y - mean_fn, sigma_trend, sigma_obs)` is a scalar Kalman filter written as a `pytensor.scan` and entered as `pm.Potential("level_marginal_loglik", ...)`; `a0 = 0, P0 = 0`, so the first prediction is `N(0, sigma_trend^2)`, matching the explicit walk's `level[0]`. `pm.sample(..., compile_kwargs={"mode": "NUMBA"})` is **required, not an optimization**: under the C backend the scan's per-step overhead makes the fit ~3x slower than the explicit latent. numba reaches a base install through pytensor (`pymc>=5.27.0` is the floor for that reason). After sampling, `_attach_recovered_level` rebuilds the mean function from the draws (`_mean_function_draws`, shared with the PPC so the two cannot disagree about what it is), runs forward-filtering backward-sampling in numpy vectorized across draws (`_ffbs_local_level`), and writes `posterior["trend"]` with the explicit path's exact dims `(chain, draw, trend_dim_0)` — so `rca.py`'s trend delta and the PPC read it unchanged. Seeded from `random_seed` on its own `SeedSequence` stream (`_seed_stream`), so a seeded fit stays a pure function of its inputs. `tests/test_kalman_level.py` checks the filter against the dense Gaussian marginal and the sampler against the closed-form conditional; `test_marginalized_level_samples_the_same_posterior` pins old-path/new-path equivalence on a fitted world.
- **ADVI / full-rank ADVI: explicit.** `trend = Deterministic(cumsum(sigma_trend * trend_z))`, non-centered, and an observed `obs` node — PSIS k̂ was measured against this form.
- **Diagnostics** (`_nuts_diagnostics(..., var_names=sampled)`) run over `model.free_RVs` only, with `az.summary(kind="diagnostics")`: the recovered trend is an exact conditional draw and has no ESS of its own worth reporting, and summarizing ~700 trend states cost ~1.5s per daily fit. `min_ess_bulk` therefore means the worst-mixing *parameter*.
- **Trace size** halves on the NUTS path: the posterior holds `trend` but no longer `trend_z` beside it (story B's `sessions`, 709 days: 23.1 MB → 11.8 MB).

**The trend's kind (roadmap S8, opt-in; the default is an open decision).** `trend_kind(dag, target)` is the one function that decides whether a node's trend is `"level"` (above) or `"local_linear"`. A declared `trend.kind` wins; unset (`TrendConfig.kind is None`, kept distinct from an explicit `level`) falls to the default, which is `"level"` for every node. It takes the DAG so a default by role — slope on parentless flows and stocks — is a one-line change there; that policy is written in its docstring and deliberately not applied. `FitResult.trend_kind` records what was fitted.
- **Model.** `level[t] = level[t-1] + slope[t-1] + N(0, sigma_trend^2)`, `slope[t] = slope[t-1] + N(0, sigma_slope^2)`, `level[-1] = 0`, `slope[-1] ~ N(0, _SLOPE0_SD^2)` (0.1, wide). `sigma_slope ~ HalfNormal(trend.slope_sigma)`, default 0.001; `slope_sigma: 0` is the fixed-drift limit, where no `sigma_slope` variable exists and the innovation variance is a literal zero.
- **NUTS.** `_kalman_local_linear_loglik` is the two-state filter with the 2x2 algebra written in scalars (five carried states: `a1, a2, P11, P12, P22`), so the scan is still a scalar recursion under numba; started at `P = diag(0, _SLOPE0_SD^2)`. `_sample_local_linear` draws the level path and the last slope; `_attach_recovered_level(..., kind)` writes `trend` with the same name, dims and shape as ever, plus **`trend_slope_end`** (`chain`, `draw`) — the slope at the last fitted period only. A per-period slope would double the trend's share of every such trace in a byte-bounded cache, and the last slope is all a forecast reads. **The draw is a Durbin–Koopman simulation smoother, not backward sampling.** Carter–Kohn inverts the 2x2 one-step prediction covariance each period, which is singular under fixed drift and, to machine precision, at the first periods of any draw with `sigma_trend` near 1e-9 (one observation cannot separate the level from the slope that produced it); written that way such draws came back NaN or tens of sds off the data (a stress run over synthetic draws; no fitted posterior has been seen to reach it). The smoother simulates a path from the prior, smooths the difference `r - r+` with the adjoint recursion, and adds it back — exact for a linear Gaussian model, and it divides only by the scalar innovation variance.
- **ADVI, and NUTS under a declared likelihood (roadmap S20).** `_level_is_marginalized` is false for both, so a `local_linear` node with `likelihood: negative_binomial` or `mean_scaled_gaussian` samples the slope as an explicit latent under NUTS; it is never downgraded to a level. That one NUTS path uses `_EXPLICIT_SLOPE_TARGET_ACCEPT = 0.97` (planted worlds: 18 and 21 divergences at 0.9, 1 and 1 at 0.97); every other fit keeps 0.9. The explicit form of the same model: `trend_slope0_z`, `trend_slope_z` (absent under fixed drift) and `trend_z`, non-centered, with `trend_slope_end` as a `Deterministic`. `tests/test_local_linear_trend.py` pins marginalized-vs-explicit agreement under NUTS; PSIS k̂ has **not** been measured against this form.
- **After the fit.** `trend_at(posterior, t_idx)` is the trend at fitted-index positions with the forecast mean path past the end (flat, or `trend[-1] + k * slope[-1]` when `trend_slope_end` is present); `simulate_trend_forward(posterior, horizon, rng)` adds the innovations. `run_rca`'s trend delta reads the analysis window through `trend_at`, which on a local-level fit is exactly the old clip to the last fitted index. Anything new that projects a trend past its fit must call one of these two rather than index `trend[-1]`.

**Undefined periods are missing observations (roadmap S21).** `_observation_mask(defn, target, parents, data)` returns one boolean per fitted period (after the lag trim) plus `by_series`, the count each series made unobserved. A period is unobserved when the target is NaN, when a parent is NaN at its lag (the regression has no value; the child's own value is set aside), or when a formula node's residual is non-finite (`<formula>`). `_validate_columns` no longer refuses NaN; it refuses `±inf` by name. `_enforce_fit_length` counts observed periods (`n_unobserved` argument), and `_enforce_unobserved_share` refuses above `MAX_UNOBSERVED_SHARE = 0.5`. `_prepare_series(..., observed=)` normalizes over observed periods and writes an exact `0.0` placeholder at unobserved ones that no likelihood term reads. NaN must never reach the filter, since NaN × 0 is NaN. `fit_metric` sets `mask = observed if any unobserved else None`, and **`None` runs exactly the pre-S21 graph**. Every masked function takes `observed=None` and keeps its old branch. With a mask: both Kalman filters predict without updating (`m_t` scales the gain and the log-likelihood term); `_ffbs_local_level` keeps the predicted moments as the filtered ones; `_sample_local_linear` uses Durbin and Koopman's missing-observation recursion (`v = 0`, gain 0, `rho <- T' rho`); the explicit latent indexes `(mean_fn + trend)[obs_idx]` and `y[obs_idx]` for every likelihood; `_posterior_predictive_draws` returns `(n, n_observed)` arrays; `_ppc_diagnostic` gets `y[observed]`; `_ppc_band(..., observed=)` spans the calendar with `None` at unobserved periods plus `n_observed` / `unobserved`. Collinearity, the zero-share warning and S20's support check read observed rows only. `FitResult.observed` holds the mask (metered by `_fit_series_nbytes`). `diagnostics` always carries `n_periods` / `n_observed`, and carries `unobserved` and `unobserved_warnings` when any period was skipped (`_unobserved_record`, dates capped at 20). `fit_window_record(fit)` is the one builder of `fit_window` for `GET /metrics/{name}`, the RCA node (which adds `extended_for`) and MCP's `explain_metric`. Tests: `tests/test_undefined_periods.py` (closed-form filters and smoothers with rows removed, the policy and refusals, the planted weekly world, the masked-Kalman vs masked-explicit agreement for both trend kinds, and RCA plus what-if end to end).

Internals are three helpers, each documented in-code:
- `_prepare_series(defn, parents, data, target)` → `(y, X, scale, y_mean, y_std, x_stds, dates, fitted, dropped)`. Formula nodes fit the z-scored residual (X is None); probabilistic nodes get one z-scored regressor per parent, lag-shifted and trimmed by `max(lags)` (the floor is `_enforce_fit_length`'s, on observed periods); normalization is over the observed periods when `observed=` is passed (S21, above); `scale[i] = x_std_i / y_std`. **A parent whose (shifted, trimmed) column has zero variance is dropped** (issue #113), where "zero variance" is `stats.effectively_constant` — range within `CONSTANT_SERIES_REL` (1e-9) of the series' own level — and never `std() == 0`, which a parent held at 4.99 passes with a std of 8.9e-16 and a `beta_raw` of 1e13 (grill 2026-10-05 H1). `_normalize` refuses on the same helper, so the drop and the refusal cannot disagree about a column; the target's own series and the formula residual go through it too, the residual judged against the target's level (`level=`) because an exact identity's float residue is 200% of its own magnitude. Any new "is this series flat?" test in the engine calls that helper. The statistics of the drop: a constant column is not identified and carries no information about the target's movement, so leaving it out cannot change the posterior on the rest. `fitted` is the parent axis of `X`/`beta`/`beta_raw` (DAG order minus the dropped), `dropped` the `{parent, reason}` records; both reach `FitResult.parents` / `FitResult.dropped_parents`, and a WARNING names each drop. Every consumer that indexes a coefficient — `fit_metric`'s own sign check, `rca.run_rca`'s posterior branch, `simulate.run_scenario`'s `beta_axis`, the API's `fitted_parents`, and `app.js`'s `labelBetaEdges` / `renderPosterior` — walks `fit.parents`, never `list(dag.predecessors(name))`, for exactly this reason. All parents constant still raises, with a reason in the author's terms.
- `_seasonal_component(seasonality, t)` — Fourier terms, Nyquist-filtered by `identifiable_harmonics(period)` (harmonic `k` is kept only when `2k < period`; below that the column is identically zero or collinear, so the parameter would be pure prior — period 3–4 keep one harmonic, ≥ 5 keep both). `seasonal_window_delta` reads posterior variables by name and **must** apply the same filter. Both unidentifiability modes land in `diagnostics["seasonality_warnings"]`: too little data (`len(y) < 2·period`) and dropped harmonics (a property of the period, which more data never fixes). Period < 3 is rejected at parse time.
- After fitting, `expected_signs` declarations are checked against the `beta_raw` posterior: < 10% mass on the declared side → `diagnostics["sign_warnings"]` (passed through per-node in RCA responses and shown in the UI). Not a constraint — a diagnostic.
- `_ppc_diagnostic(y, y_rep, mu, target, grain)` — roadmap S3, described under its own heading below. The draws come from `_posterior_predictive_draws(...)`, which runs **inside** the `pm.Model()` context — on the explicit path it calls `sample_posterior_predictive` on the `obs` node; on the marginalized NUTS path there is no observed node, so it draws `mu + trend + N(0, sigma_obs^2)` in numpy from the joint draws, which is that node's distribution exactly; the verdict is attached afterwards as `ppc_status` / `ppc` / `ppc_warnings`. `_ppc_band(...)` runs on the same draws and keeps the per-period quantiles S10 plots, on `FitResult.ppc_band` rather than in `diagnostics` — see its own heading below.
- `_collinearity_diagnostic(X, parents, target, grain)` — roadmap S4, described under its own heading below. Computed on `X` *before* sampling (it is a property of the design matrix, not the trace) and attached afterwards as `collinearity_status` / `collinearity` / `collinearity_warnings`.
- `_intervention_columns(defn, dates, grain, target)` → `(X_iv, fitted_ivs, records, dropped)` — roadmap S24. One 0/1 column per declared intervention over the fitted dates (`intervention_indicator`: `1[t >= date]` for a step, `1[date <= t <= until]` for a pulse, dates snapped to the grain by `intervention_record`). A constant column — no instance inside the window, or on throughout — is dropped under the #113 mechanism with its own two reasons, onto `FitResult.dropped_interventions`. `_intervention_component(fitted_ivs, X_iv, y_std)` puts one `beta_intervention_{name}` RV per fitted intervention on a **separate** stacked axis, `beta_intervention` / `beta_intervention_raw = beta_intervention * y_std` (the column is not z-scored, so the business-unit prior rescales by `1 / y_std` alone) — never appended to `beta`, whose axis is `fit.parents`. `FitResult.interventions` is that axis (the records, YAML order minus dropped); `FitResult.fit_start` is the node's declared regime start when it cut the window (`fit_metric` applies it after the `fit_end` cut, whole periods *starting* on or after it, before `_enforce_fit_length`). The columns join `X` in the collinearity check (`design_names = fitted_parents + intervention names`), the PPC mean function (`ppc["conditioned_on_interventions"]` names them) and the sign check (`expected_signs` may name an intervention; read against `beta_intervention_raw`).
- `_regression_component(defn, parents, X, scale)` — one `beta_{parent}` RV per parent (parent-specific prior → shared `coefficient` prior → `Normal(0, 1)`), stacked into `beta = Deterministic(...)` plus `beta_raw = beta / scale` (business units). Priors are stated in business units and rescaled via `scale_prior_params(distribution, params, scale)`; unknown distributions raise.

Inference: `nuts` → `pm.sample(draws, tune, target_accept=0.9, chains=chains, compile_kwargs={"mode": "NUMBA"})` on the marginalized model; `advi`/`fullrank_advi` → `pm.fit(n=vi_iterations).sample(draws)`. Returns a `FitResult` (trace + normalization constants + fitted period-start `dates` + `grain` + `fit_end` + diagnostics).

#### Observation models other than the Gaussian (roadmap S20, first half)

`MetricDefinition.likelihood` is one of `parser.LIKELIHOODS`: `gaussian` (default), `negative_binomial`, `mean_scaled_gaussian`. The parser refuses any of the non-default ones on a formula node (the fit is on a signed residual) and `negative_binomial` on `kind: rate`; `_check_likelihood_support` refuses, at fit time and before sampling, a series outside the support (negative values; fractional values for the count), reading the **fetched** values rather than `y * y_std + y_mean`, whose round trip turns an exact 0 into -8.9e-16. It also refuses `mean_scaled_gaussian` on a series with `_MEAN_SCALED_MAX_ZERO_SHARE` (half) or more exact zeros: measured on White Cube's `contraction_mrr` in the fit windows that zero-heavy, the shrinking variance pulls the level onto the zero periods and the null surprise score's 7-day sd was 3.1 against the default's 1.8. Below a half it measured no worse than the default on any node.

Three decisions are load-bearing:

1. **Identity link.** The mean on every path is `y_mean + y_std * (alpha + trend + seasonal + X @ beta + ...)`. The count's observed node is on the raw scale with `mu = _positive_mean(that)`; the mean-scaled Gaussian's is in normalized units with `sigma = _mean_scaled_sigma(sigma_obs, mu_raw, y_mean)`. So `alpha` / `trend` / `beta` / `beta_raw` keep their additive meaning and **nothing in `rca.py` or `simulate.py` changed**: `beta_raw x delta-parent`, the trend and seasonal deltas and the UI trend band read the trace as before (`test_rca_reads_a_count_node_with_a_parent_as_it_reads_a_gaussian_one`). A log link would have made every one multiplicative. The cost is the soft floor (`_MEAN_FLOOR_SHARE`, 2% of the series mean) that keeps the mean positive; `_positive_mean` takes numpy or `pytensor.tensor` so the graph and the replicates share one definition.
2. **The dispatch is explicit and disclosed.** Non-Gaussian means no Kalman marginalization: `trend_z` is sampled on the default C backend (numba measured 1.4-1.5x faster for this path too, but on the planted count world of `tests/test_likelihoods.py` it took the divergence count from 8 to 21, so it is not adopted until that is understood), and `diagnostics["likelihood"]` / `diagnostics["level"] = "explicit_latent"` are set. Those two keys exist **only** on a node that declared a likelihood, so a Gaussian fit's diagnostics, posterior and band are value-for-value what they were (`test_an_undeclared_node_is_fitted_exactly_as_before`). `FitResult.likelihood` carries the name.
3. **One definition of an observation.** `observation_draws(likelihood, mu, noise, y_mean, y_std, rng)` draws replicates in normalized units from `LIKELIHOOD_NOISE_PARAM[likelihood]` (`sigma_obs`, or `nb_overdispersion` for the count, which has no `sigma_obs`). The PPC uses it for every non-Gaussian fit on every sampler, so the four statistics and the band are computed in the units they always were; `knowledge/benchmarks/innovation_score.py` uses it for its forecast.

`nb_overdispersion ~ HalfNormal(1)` is the count's extra coefficient of variation: `Var = mu + nb_overdispersion^2 * mu^2`, PyMC's `alpha = 1 / (nb_overdispersion^2 + 1e-6)`. `_zero_inflation_warnings` is skipped for the count (zeros are in its support; the PPC's `min` speaks instead) and kept for the mean-scaled Gaussian.

Not built: a zero-inflated variant, a variance proportional to the mean squared, and any surface beyond the fit's diagnostics (the RCA node payload, MCP shaping and the UI do not name the likelihood).

#### The compile cache: one fit must never run another fit's code (roadmap C65, `engine/compile_cache.py`)

PyTensor compiles on its numba backend from generated source, so every function is called `numba_funcified_fgraph`, `elemwise`, `subtensor` and so on. numba keeps same-named functions apart in compiled code with a `v<uid>` tag in the symbol name. Through PyTensor 2.38.2 that uid was numba's own counter, which starts at 1 in every process, and the compiled code was cached on disk under a key built from the graph, which does not contain the uid. Two processes that each compiled a different graph first therefore wrote two cache entries whose symbols have the same name; a process that loads both keeps one definition (the symbols are `linkonce_odr`, first loaded wins) and the second function runs the first one's code. A second tag in the name is built from a Python set and depends on the string hash seed, so two writers agree on it about 1 time in 80 by chance and always under a fixed `PYTHONHASHSEED`.

Measured on 0.3.0 (lock on PyTensor 2.38.2) from an empty cache with a fixed hash seed: process 1 fits node A, process 2 fits node B, process 3 fits A then B and returns **A's posterior for B exactly**, R-hat 1.00, no divergences. With models of different shape it is an `IndexError` in a compiled node or a non-finite posterior. In every such case produced, the posterior predictive check went `severe`; R-hat, ESS and divergences never moved.

Two things fix it, and they are not interchangeable:

1. **`pytensor>=2.38.3` in `pyproject.toml`.** That release draws the uid at random (`pytensor.link.numba.cache._RandomUidIter`), in every process that imports PyTensor, sampling chains included. It is named directly, against the "raise PyMC's floor instead" rule beside it, because PyMC 5.28 admits 2.38.2. This stops bad entries being written.
2. **`ensure_safe_compile_cache()`**, at the top of `fit_metric` and in `warm_inference_imports`. An upgrade does not clean a cache: measured, 2.38.3 reading a cache 2.38.2 wrote returns the wrong function exactly as 2.38.2 does (`test_entries_an_older_pytensor_wrote_are_never_loaded` reproduces that on the installed version and skips if it ever stops being true). So breakdown never reads PyTensor's own `numba/` directory. The module's docstring carries the one table of everything it mutates and why; in short: `pytensor.link.numba.cache.NUMBA_CACHE_PATH` is pointed at `<base_compiledir>/numba-unique-ids`; `numba__cache=False` is appended to `PYTENSOR_FLAGS` in `os.environ`, with `BREAKDOWN_NUMBA_CACHE_HARDENED=1` beside it, for Python processes started from this one that never import the module; and `preload_forkserver_modules` preloads `breakdown.engine.compile_cache_preload` so forkserver chains run it and keep their cache. A child that imports it sees the marker, knows the `False` is ours and not the user's, and redirects itself.

It does not patch numba. An earlier cut of this fix replaced numba's counter itself; with the floor that was dead code on every supported install, so it was removed. What remains is a read: if `FunctionIdentity._unique_ids` is still an `itertools.count` (a PyTensor below the floor, forced in) or is missing, the cache is turned off for the process with a warning. A user's own `numba__cache=False` is left alone and nothing is applied.

This is process-wide state; the thing protected is a symbol table every compiled function in the process shares. Turning the cache off instead was measured at roughly three times the wall time on a run of four short fits, which is why it is the fallback and not the fix.

Not addressed: a seeded fit can differ slightly between the process that first compiles it and later ones that load it from the cache (measured on the 2.38.3 lock: one seasonal node's `alpha` 0.0518 cold, 0.0532 on every warm run; a second node identical). That is fastmath re-optimizing the linked-in copy of a callee, upstream behavior, and well inside Monte-Carlo error. A test that pins a seeded value to more digits than that can pass or fail by cache state.

#### The sampler budget is defined once, here (roadmap C27)

**`NUTS_DRAWS = 500` · `NUTS_TUNE = 1000` · `NUTS_CHAINS = 4` · `ADVI_ITERATIONS = 20_000`**, module-level constants above `fit_metric` with the reasoning beside them. Every other spelling reads them: `run_rca`/`run_scenario`'s `draws=` default, `POST /analyze/{name}`'s three `Query(default=...)`, and — checked rather than imported, because there is no build step — the numbers `app.js` prints and the defaults `docs/api-reference.md` documents.

It is one place because it was three, and they disagreed. `/analyze` declared `tune=500` while the analysis routes inherited `fit_metric`'s `tune=1000`; `fit_metric`'s own `draws=1000` was contradicted by the `500` every route passed. Warm-up is where NUTS adapts step size and mass matrix, so through v0.1.1 the same node over the same window returned a posterior from a different adaptation depending on which URL asked, with nothing in either payload saying which — a fit is meant to be a pure function of (DAG, data, target). It was harmless while `/analyze` was the only NUTS path and the analyses ran ADVI (which never reads `tune`); **S2's Option C put every route on NUTS and put both budgets on the same sampler.**

The values: `tune` standardized **up** to PyMC's own default, the more conservative of the two and the only direction that moves no RCA or what-if figure. Measurement did not pick it — 5 seeds × 4 probabilistic nodes of `knowledge/b2b_mrr_tree.yml` at 500 vs 1000 warm-up: two nodes better at 1000, two worse, and the seed-to-seed spread at *fixed* settings (3 to 196 divergences on one node) far larger than the gap between the budgets. So the tie broke on cost (~15–30% wall clock, on `/analyze` alone) and on the UI, which had been telling readers "after 1,000 discarded tuning steps" all along. `draws` standardized **down** to the 500 every route already ran; bulk ESS at 500 × 4 measured 213–921 against the 100 that flags a fit `suspect`, and doubling it would halve `MAX_CACHED_TRACE_BYTES`'s capacity (a NUTS fit is 27.0 MB — see the trace-cache note below). `vi_iterations` had *not* split — nothing overrides it and no route exposes it — and is hoisted anyway, because one spelling today is exactly what `tune` had before `/analyze` grew its own.

Enforced by `test_the_sampler_budget_is_defined_exactly_once`, `test_no_sampler_budget_is_written_as_a_literal` (AST-walks `engine/`, `api/`, `mcp/server.py`, `cli.py`, `doctor.py` for a literal `draws`/`tune`/`chains`/`vi_iterations` at any call site, parameter default or `Query(default=)`), `test_every_rendered_sampler_budget_matches_the_engine` (app.js) and `test_the_documented_route_defaults_are_the_route_defaults` (api-reference.md).

#### PSIS k̂, and why it is a disclosure rather than a trigger (roadmap S2)

Every variational fit is scored with **`_psis_khat(approx, n_draws, random_seed)`**, the diagnostic of Yao et al. (2018): treat `approx` as an importance-sampling proposal for the true posterior, form the log ratios `log p(θ, y) − log q(θ)`, and fit a generalized Pareto to their tail (`arviz.psislw`). The shape parameter k̂ is how heavy that tail is, i.e. how far q sits from p.

Both terms come from PyMC's own symbolic machinery, in the model's **unconstrained** space where q lives: `approx.set_size_and_deterministic([approx.sized_symbolic_logp, approx.symbolic_logq], size, 0)` clones both against the *same* draws, so the ratio is a ratio of comparable densities on one sample. `sized_symbolic_logp` is `model.varlogp + model.datalogp` with the change-of-variables Jacobian; `symbolic_logq` is whatever the fitted family supplies — which is the reason for going through it rather than reconstructing the variational density by hand: mean-field and full-rank each answer for themselves and the diagnostic needs no branch. Seeding mirrors `Approximation.sample_dict_fn`: `reseed_rngs(find_rng_nodes(...), random_seed)`.

Bands, and why three: `_KHAT_GOOD = 0.5` (finite variance — close), `_KHAT_UNUSABLE = 0.7` (the conventional PSIS bar: past it neither the variance nor, past 1, the mean is finite, and reweighting cannot rescue it). `khat_status` is `ok` / `suspect` / `unusable` / `unavailable`. **`unavailable` is rule 3**: a non-finite k̂, a Pareto fit that failed, or too few finite ratios yields `khat: None` plus a named status and a reason — never a NaN on its way to `allow_nan=False` JSON or to `round_floats`, which would render it `null` and read as "no verdict".

`fit_quality` stays the two-valued gate and goes `suspect` when *either* check fails, so every existing consumer's `=== "suspect"` test keeps working; k̂ is the evidence beside it, the way `max_rhat` is for NUTS. An `unavailable` k̂ does **not** flip it — unchecked is not failed — but it does carry a `khat_warnings` entry saying so, because silence reads as a clean bill of health.

#### k̂'s own error, and the seed that stopped it wandering (roadmap S22)

k̂ is fitted to the tail of `_KHAT_DRAWS = 1000` sampled importance ratios, so it is an estimate with sampling error, published — until 2026-08-27 — as a bare number. Two independent fixes, and the roadmap row names them (a) and (b).

**(a) One seed, read from one place.** `run_rca` and `run_scenario` each wrote `random_seed=0` at their own `fit_metric` call site and `POST /analyze/{name}` passed nothing, so the manual-fit route returned a different posterior — and a different k̂ — from two identical requests (measured on the White Cube tree at full window, 2026-08-27: `customer_churn_rate` 1.23 then 1.91, `trials_started` 0.94 then 1.19; the same pair had measured 1.23/0.79 and 0.89/0.77 five days earlier, which is the point). All three now pass **`FIT_RANDOM_SEED`**, defined beside the four sampler budgets and for the same reason, and `test_every_fit_the_engine_runs_for_a_caller_is_seeded` AST-walks the package for a `fit_metric(...)` — direct or through `asyncio.to_thread` — that does not pass it. `fit_metric`'s own default stays `None`: a library caller may want an unseeded fit; a *server* may not answer the same question two ways.

**(b) The error, and what it means for the bands.** `_khat_se(khat, log_ratios)` is the generalized Pareto shape parameter's asymptotic standard error, `(1 + k̂) / √M` over the M tail points ArviZ actually fits (Smith 1985; Hosking & Wallis 1987), scaled by `M / (M + _GPD_PRIOR_K)` because `arviz.stats.stats._gpdfit` is an empirical-Bayes estimator that shrinks toward 0.5 with prior weight 10 and shrinks its variance with it. M is recomputed with `_khat_tail_len`, mirroring ArviZ's own cut (`ceil(min(n/5, 3√n))`, floored at `log(tiny)`) rather than assumed from n — 1000 draws give **95** tail points, not the 200 an earlier comment here claimed. Checked against what it describes rather than trusted: holding one approximation fixed and re-estimating k̂ over 60 independent draws, published-se ÷ empirical-sd came out within ~10% of 1 on four posteriors with k̂ from 0.03 to 1.15 (the exact ratios are canonical in the [white paper](../../knowledge/statistics_whitepaper.md)'s S22 revision entry — the 2026-08-29 grill found this figure restated at two precisions across four files, and a measurement quoted in more than one live document rots in one of them) (`test_the_published_khat_error_is_the_error_the_estimate_actually_has` runs the 20-replicate version).

The error is **large**: ~0.15 near the 0.5 bar, ~0.2 near k̂ = 1 — most of the width of the `suspect` band itself. Buying it down costs n^(−1/4) (the tail grows as √n), so halving it means 16× the draws; S22 reports the error instead, and `_KHAT_DRAWS` is the constant that would move if that is ever revisited. `khat_se` is `None`, never `0.0`, where the asymptotics do not apply (k̂ ≤ −0.5, or a tail ArviZ itself gives up on) — rule 3 one field over from where S2 applied it, and a zero would be worse than a null because it would make every band edge look resolved.

**`khat_borderline`** is the consequence: `min(|k̂ − 0.5|, |k̂ − 0.7|) < khat_se`. `khat_status` deliberately keeps meaning *which band the point estimate is in*, so no consumer has to reinterpret it and the UI's "PSIS k̂ is above 0.5" tooltips stay true; the flag is the separate statement that the band is not resolved. It **does** flip `fit_quality`, including from an `ok` k̂ — the gate asks whether the fit can be trusted as-is, and "not shown to be far from the posterior" is not an answer to it. The demo tree has a live case: `trial_conversion_rate` scores 0.854 ± 0.172, `unusable` on the point estimate and unable to separate `unusable` from `suspect`.

The uncertainty rides *inside* the single `khat_warnings` sentence rather than as a second entry, because every surface renders that list verbatim and a surface showing entry two without entry one would quote the caveat without the number. In the UI, `khatNote()` takes the **node** rather than the bare status for the same reason the flag exists: a borderline `ok` would otherwise render nothing at all, which is the fifth rule's failure mode exactly.

**No escalation, and that is the finding rather than an omission.** The first cut of S2 re-fitted an `unusable` node with NUTS behind the caller's back, capped at four per analysis. Then the measurement came in: mean-field fails the check on *essentially every real node* (k̂ far above every threshold on the demo trees — the exact per-node figures are canonical in the [white paper](../../knowledge/statistics_whitepaper.md)'s S2 entries), which made "escalation" the common path rather than a rescue — and the cost argument that justified ADVI collapsed alongside it (the 106-metric B2B tree holds exactly five probabilistic fits, and fitting all five measured 31.3s ADVI against 28.0s NUTS — the exact sampler was the faster of the two). So the default moved to NUTS everywhere and the escalation machinery came out: `MAX_ESCALATIONS`, `escalation_budget_warning`, `escalate_on_khat`, the `escalated` status and the "re-fitted with NUTS" UI badge are all gone.

What k̂ does now is make the opt-in honest: `inference_method` is a promise about which sampler runs, and on the `advi` path the caller has explicitly bought speed, so spending 2-20× to escalate is exactly the trade they declined. The remedy travels in `khat_warnings` instead — re-run without `inference_method=advi`, or upgrade one node with `POST /analyze/{name}?inference_method=nuts`.

**`cached_fit_is_usable(fit, inference_method)`** is the one place the reuse rule lives, imported by both orchestrators so the two cannot drift. Reuse is allowed only *upward*: a cached NUTS fit answers an `advi` request (it is the thing being approximated, and reusing it is free), a cached approximation does **not** answer a `nuts` request. `traces` is shared by every viewer of a process, so without this one colleague's deliberate `?inference_method=advi` triage run would silently decide the sampler behind everybody else's default analysis of the same window. It is the read-side twin of `_fit_rank` in `api/main.py`, which orders the same two methods on the write side.

#### Posterior predictive checks: is the model right for the data? (roadmap S3)

**`_ppc_diagnostic(y, y_rep, mu, target, grain)`** answers the question R̂, ESS, divergences and k̂ all leave open: *could this fitted model have generated the series it was fitted on?* Convergence says the sampler explored the posterior; k̂ says a variational approximation is close to it; neither is about the model. A misspecified node passes both in silence as long as it converges (white paper §3.2 #5).

Four test statistics — `min`, `max`, `resid_max`, `resid_acf1` — each scored as a two-sided posterior predictive p-value with a **mid-p** correction. Two bands: `moderate` at p < 0.10, `severe` at p < 0.02, deliberately wider than the conventional 0.05/0.01 because four statistics per node cross a 0.05 bar 19% of the time by chance and these are disclosure triggers rather than hypothesis tests.

Three implementation decisions are load-bearing and easy to undo by accident:

1. **`sd` is not a statistic, and must not become one.** `_prepare_series` z-scores `y` and `sigma_obs` is free, so the replicated standard deviation matches the observed by construction — measured p = 0.479 / 0.499 / 0.521 across a well-specified, a t(3) and a Poisson world. A statistic that cannot fail reads as a check that passed. `test_ppc_omits_the_dispersion_statistic_that_cannot_fail` pins this.
2. **`mu` is reconstructed in numpy, not stored as a `pm.Deterministic`.** It is an exact function of `alpha` / `trend` / `beta` plus the seasonal coefficients, all already in the trace. Adding it to the graph would put a second trend-sized array on every trace forever, in a cache whose cap is measured in gigabytes (rule 2).
3. **The posterior is thinned to `_PPC_DRAWS` before replicates are drawn**, not after — a 4-chain, 1000-draw trace over an 830-period window is 3.3M floats of replicates and as many again of `mu`, on every fit, for precision the p-value cannot use.

Unlike S4 it **does** move `fit_quality`, but only on `severe`, and the policy is written as `_ppc_moves_fit_quality(status)` rather than an inline comparison so it is greppable and directly testable. The asymmetry is the finding: a collinear design produces a *correct* fit that is properly unsure about the split, while a model that cannot generate its own data is not correct. `moderate` stays out of the gate — wiring it there would make `suspect` the common verdict and drain it of meaning — and `unavailable` stays out because an unchecked model is not a failed one (the rule S22 applied to k̂'s borderline band). Because `severe` is the only thing that can set `suspect` on a NUTS fit, `app.js`'s suspect-explanation branch had to become conditional: it previously said "one of R̂, the divergence count or the effective sample size crossed the threshold" unconditionally, which would now name a cause that did not happen.

Threading follows S4 exactly — `model.py` → `rca._node_out` (`ppc_status` / `ppc` / `ppc_warnings`) → `simulate.py` (verdict + sentences, numbers left on the fit) → `mcp/shaping.compact_rca` and `compact_scenario` (verdict always, per-statistic evidence only when not `ok`) + `RCA_HOW_TO_READ` / `WHATIF_HOW_TO_READ` + `mcp/server.explain_metric` (evidence in full) → `app.js` (`ppcNote` / `PPC_NOTE`, RCA header chip, what-if chip and block, the export's header line and `caveatBlock`, and the metric card's `bits` row where the `ok` case prints so "reproduces its data" and "never checked" cannot look alike).

#### The band behind the verdict, and where it is allowed to live (roadmap S10)

**`_ppc_band(y, y_rep, dates, y_mean, y_std, is_residual, target)`** runs beside `_ppc_diagnostic` on the same draws, and keeps what that function summarizes away: five quantiles of `y_rep` per fitted period (`lo95`/`lo50`/`median`/`hi50`/`hi95`), the observed series, the `dates`, and the indices where the observed value falls outside the 95% band. All in the **raw units of the fitted quantity**, all JSON-safe, all withheld together under a named `reason` if anything is non-finite — a hole in a band reads as certainty, which is the opposite of not knowing (rule 3).

Two placement decisions carry the item:

1. **It is a field on `FitResult`, not a key in `diagnostics`.** `diagnostics` is returned whole by `GET /metrics/{name}` and its `ppc` block is copied onto every RCA node and shaped into every MCP payload. This array scales with the fitted window — 88 kB of JSON on a 790-day node against ~600 bytes for the verdict — so riding there would put chart data on each of a 106-metric analysis's nodes and hand it to an agent that cannot see a chart. `test_no_per_node_payload_carries_a_series` enumerates rather than pinning `ppc_band` by name, since the next author to want a per-period array will not call it that.
2. **`_trace_nbytes` counts it, and now counts `dates` too.** The store measures the trace's xarray groups and, before this, nothing else — so two per-period terms sat outside the byte budget that is supposed to bound the thing that grows (rule 2). Each was individually small enough to justify skipping, which is the `slice_cache` argument verbatim. `summary_json` remains a *named* exception, because it is filled lazily on the first `GET /metrics/{name}`, after the store already weighed the entry; `test_every_window_scaled_field_on_a_fit_is_metered_or_named` enumerates `FitResult`'s fields against the three categories so a new one cannot join silently.

Recomputing on demand was rejected before either: `sample_posterior_predictive` needs the model *graph*, not the trace, so a route would have to refit the node — a minute of NUTS to redraw a chart, and a second posterior that is not the one the published p-values came from.

Served by **`GET /metrics/{name}/ppc`**, which picks the fit with the same `_pick_fit` the metric route summarizes (two routes choosing independently is how a chart comes to illustrate a verdict about a different window) and answers 200 in all three of its states, because "this node has no band" is information rather than an error.

#### Parent collinearity: naming the ridge k̂ can only detect (roadmap S4)

**`_collinearity_diagnostic(X, parents, target, grain)`** answers the one question a wide posterior cannot answer for itself: *which* parents the model cannot tell apart. Correlated regressors leave the likelihood almost flat along a ridge, so the data pins the parents' **sum** and says little about the **split** — and per-parent `contributions` / `share_of_gap` are exactly that split. Since S2 made NUTS the default, the interval on each parent is honestly wide; nothing said the two widths were one ridge measured twice.

It runs on `X` as the model sees it — z-scored, lag-shifted, trimmed, in `list(dag.predecessors(target))` order — so a lagged parent is correlated at its lag. Two channels, because they catch different shapes: pairwise |r| cannot see `x4 ~ x1 + x2 + x3` (every pair near 0.58, the design degenerate), and VIF cannot say which parents to look at. VIF is computed only for **three or more** parents; with two it is identically `1/(1 − r²)` and would restate the pairwise number.

Two bands each, for the reason k̂ has three — "the split is softer than the sum" and "the split is not a measured quantity" ask different things of a reader: `_COLLINEAR_R_MODERATE = 0.7` / `_COLLINEAR_R_HIGH = 0.9` (Dormann et al., 2013 for the first; ≥ 81% shared variance for the second), `_COLLINEAR_VIF_MODERATE = 5.0` / `_COLLINEAR_VIF_HIGH = 10.0` (Kutner et al., 2004). The VIF bars are deliberately looser than the pairwise ones convert to (0.7 → VIF 1.96, 0.9 → 5.26) because VIF is a *joint* quantity over k−1 regressors, so a wide node raises it for honest reasons. The demo tree is what set the moderate bar: `trial_activation_rate` / `trial_days_active` measure |r| = 0.863 over the 62 weeks an RCA fits them on, and a single 0.9 trip-wire would have passed in silence the node whose split moves 1.6 points across BLAS implementations from one seed.

**`unavailable` is rule 3**: a non-finite or constant column gives a 0/0 correlation, so the whole check is withheld under a named status with its reason rather than emitting NaN (a 500 through `allow_nan=False`, a `null` through `round_floats`) or a zero, which would read as "these parents are unrelated" — the most dangerous of the three. A parent that is an exact linear combination of its siblings gets `{"vif": null, "status": "unbounded"}` for the same reason, with the finding kept.

It never moves `fit_quality`, and the asymmetry with k̂ is deliberate: a bad approximation is a bad fit, while a collinear design produces a *correct* fit that is properly unsure. What is unsafe is reading one parent's number alone, which is what `collinearity_warnings` says. The threading follows `sign_warnings` exactly — `model.py` → `rca._node_out` (`collinearity_status` / `collinearity` / `collinearity_warnings`) → `mcp/shaping.compact_rca` (verdict always, evidence only when not `ok`) + `RCA_HOW_TO_READ` + `mcp/server.explain_metric` → `app.js` (`collinearityNote` / `COLLIN_NOTE`, the RCA header chip, the export's caveat block, and the metric card's `bits` row where the `ok` case is printed so "separable" and "never checked" cannot look alike).

`FitResult` also carries **`summary_json`** — the memoized JSON-safe `az.summary` of its own trace, filled in on first request by the API's `_fit_summary`. The trace is immutable once fitted, so its summary is too. It is declared on the dataclass rather than attached ad hoc from outside for a specific reason: summarizing an 830-day trace costs ~1.1s, so adding `slots=True` here later would silently turn the memo off and put that second back on every `GET /metrics/{name}`, a defect no test would name.

### `compute_shapley(formula, parent_names, baselines, actuals, node=None) -> Dict[str, float]`

Pure Shapley enumeration (O(2ⁿ)): distributes `formula(actuals) − formula(baselines)` across parents; values sum to the gap exactly. `node` names the metric being attributed and is used **only** in the refusal message below, so callers that have it should pass it — `shapley_attribution` and `run_rca` both do, at all six call sites.

**`_MAX_SHAPLEY_PARENTS = 10`, and more than that raises.** The enumeration is O(2ⁿ) and RCA runs it six times per formula node (three exact games, three over the bootstrap replicates), all while holding the caller's per-tree lock — so the cost doubles per parent *and* serializes every other request behind it. End to end through `run_rca` on a developer laptop: 10 parents ~3.5s, 12 ~20s, 14 ~80s. Refusing is deliberate rather than degrading to a sampled or truncated Shapley value, which is a **different number** than the one the author asked for. The message names the node and prescribes the fix — split it into intermediate sums, which preserves the identity and keeps every attribution exact. The constant matches `_MAX_SOURCES` in `engine/simulate.py`, which caps the identical enumeration over scenario sources.

The coalition loop wraps its subtraction in `np.errstate(invalid/divide/over="ignore")`. `eval_formula` already silences numpy's warnings internally (they are *fatal* under its restricted globals — see `formula.py` below), but a formula that produced an `inf` there makes this subtraction `inf - inf` and warns here instead. A non-finite result is caught and reported by name in `shapley_attribution`, so the warning would only land in an operator's log beside a 422 that already explains itself.

### `summarize_trace(trace) -> pd.DataFrame`

`az.summary(trace, hdi_prob=0.95)`.

---

## `engine/rca.py`

All window-over-window attribution lives here.

### Window resolution and validation (both entry points)

Window args on both entry points are **keyword-only**, and the reference pair is optional. `resolve_reference_window(dag, data, target, analysis_start, analysis_end, reference_start, reference_end)` runs first: both refs omitted → the **matched adjacent block** from `grains.default_reference_window` (4× the analysis length, min 28 days, whole-week length when any node in `nx.ancestors(dag, target) | {target}` declares seasonality — `_reference_alignment` — extended to hold ≥ 1 whole period at the scope's coarsest grain, clamped to `GrainedData.date_start`; adjacency and rationale in [`knowledge/reference_window_design.md`](../../knowledge/reference_window_design.md)). Exactly one ref passed → `ValueError`. The resolved dates and a `reference_defaulted` flag are echoed top-level. The reference never affects the *fit* window — that is always all loaded history before `analysis_start`.

**Reference-window sensitivity (roadmap S23).** `run_rca(..., reference_sensitivity=True)` ends by calling `_reference_sensitivity`, which builds `_reference_alternatives` — the published block shifted back by one period (a week, or a calendar month when the scope's coarsest grain is month) and by one whole block (the smallest whole number of coarsest-grain periods that clears the block), both through `grains.shift_periods` on the block's *exclusive* end so a month-grain block stays whole months (grill 2026-10-05 M4: day arithmetic gave March 1-30 for an April reference), deduplicated on the windows `snap_window` gives at the coarsest grain rather than on raw dates, each clamped to `_earliest_readable_reference` (the same floor the default respects) and dropped with a reason when nothing readable remains — and re-runs `run_rca` under each with `reference_sensitivity=False`, `progress=None`, `allow_fitting=False`, and — in place of the caller's `traces` — a plain dict of the published run's own fits plus its `fit_failures`. No alternative ever fits, and that is enforced rather than hoped for (grill 2026-10-05 L4: handed the caller's cache, an alternative refitted any node whose fit had failed or been evicted, once each): the fit window is independent of the reference, so every fit the published run made is the fit an alternative needs, a node it could not fit is `fit_failed` there too, and the added cost is the bootstrap and the Shapley games again, twice (`REFERENCE_SENSITIVITY_SHIFTS`; rule 4's cap sits one level down on the games themselves). The result is the top-level `reference_sensitivity` dict: `status` ∈ `REFERENCE_SENSITIVITY_STATUSES` (`stable` / `unstable` / `unavailable`), `top_cause` (the published `ranked_causes[0]`), `top_cause_stable` (null when the published run ranked no cause — nothing to compare, which is not agreement), `gap_sign_stable` (gap direction judged at the node's own scale via `negligible_gap`, C5's epsilon), `compared` (⊆ `REFERENCE_SENSITIVITY_COMPARED`: what the verdict is about — `["gap_sign"]` alone when there was no top cause, `[]` when `unavailable`; the field a renderer builds its sentence from), `gap_range` over the published and every answered alternative, `reason`, and `alternatives[]` each with `shift`, `label`, `reference_window`, `status` (∈ `REFERENCE_ALTERNATIVE_STATUSES`: `ok` / `unavailable` / `gap_unavailable`), `reason`, `gap`, `top_cause`, `note`. Rule 3: an engine refusal of an alternative block (`ValueError` — coverage, an undefined target, no whole period) is caught and becomes that alternative's `reason`; a non-finite gap is withheld as `gap_unavailable`; an undefined published gap makes the whole field `unavailable`. No published number changes. `compact_rca` keeps the field with per-alternative nulls trimmed; `RCA_HOW_TO_READ` carries the reading rule.

Two guards then run on the resolved dates, called by `shapley_attribution` and `run_rca` alike, because a window that is merely *wrong* rather than *empty* produces a plausible number:

- `_validate_windows(...)` — grain- and data-independent ordering: `reference_start <= reference_end < analysis_start <= analysis_end`. Overlap is an error, not a warning (a shared period counts as both the normal regime and the departure from it); an inverted window is rejected here rather than silently snapping to an empty one.
- `_validate_coverage(frame, node, grain, snapped_ref, snapped_an, lags)` — the snapped windows must lie *fully* inside the node's own grain frame. A window entirely outside the data already raised in `_window_values`; this catches the partial overlap, which silently averages whichever periods happen to exist. Lagged parents are checked against their shifted windows and reported with the parent, its lag, and the shifted dates — the caller never typed that window, so naming the one they did type would send them looking in the wrong place. Called per node in `run_rca` in the **pre-fit scope pass** (after the `window_shorter_than_grain` check, so grain mismatch still degrades gracefully rather than raising) — see step 0 of `run_rca` below for why it moved ahead of the fits.

### `shapley_attribution(dag, data, target, *, analysis_start, analysis_end, reference_start=None, reference_end=None)`

Symmetric per-period Shapley decomposition for a formula metric at the target's grain: each parent's attribution is `means + covariance_analysis − covariance_reference` (three exact games; both windows evaluated period-by-period), so `attribution` sums to `gap = actual − baseline` exactly and the per-parent parts are returned under `decomposition`. Windows snap to whole periods (`grain` + `effective_windows` in the response); a window with no whole period raises `ValueError`. This is the `GET /shapley` contract. Raises `ValueError` if the metric has no formula.

**Non-finite results are refused, not emitted.** If `baseline`, `actual` or any attribution value is not finite (in practice a zero denominator somewhere in a window), the function raises **`NonFiniteAttribution`** — a `ValueError` subclass, so the API still turns it into a 422 carrying the message. Emitting the NaN instead reaches Starlette's `allow_nan=False` encoder as an unhandled **500 with no diagnostic at all**, and over MCP turns every number in the node into `null`. Every field downstream (gap, shares, CIs, unexplained, every ranked-cause score) would inherit it anyway.

It is its own subclass rather than a bare `ValueError` so `run_rca` can degrade *this* condition to a per-node status without also swallowing the unrelated `ValueError`s the same call raises (an over-wide parent set, a window that misses the data).

`_nonfinite_diagnosis` builds the message in terms the analyst can act on: which parent series holds zeros or non-finite values, in which window, and on which dates (truncated at `_MAX_SHOWN_DATES = 5`, as `_align_to_spine` does). Deciding which parent *is* the denominator would mean interpreting the formula, so every zero-or-non-finite parent series is named and the reader picks.

### `run_rca(dag, data, traces, target, *, analysis_start, analysis_end, reference_start=None, reference_end=None, inference_method="nuts", draws=NUTS_DRAWS)`

Root cause analysis over `nx.ancestors(dag, target) | {target}`. `traces` is the caller's cache (`app.state.traces` in the API); missing probabilistic fits are added to it in place (`fit_end=analysis_start`, keyed `(node, analysis_start)`). `inference_method` defaults to `nuts` and is passed to `fit_metric` unchanged — this path never substitutes a sampler in either direction. `advi_draws` was renamed to `draws` when the default stopped being variational; it means posterior draws per chain under NUTS and samples from the fitted approximation under ADVI, exactly as on `fit_metric`.

0. **Resolve and validate every node's scope first, before any fitting.** One pass over the sorted scope builds `scoped[node] = (grain, frame, snapped_ref, snapped_an)` and calls `_validate_coverage` there. Coverage used to be checked per node *inside* the attribution loop, which runs after the fits — so a window outside the loaded data paid for an ADVI fit of every ancestor (minutes, holding the caller's lock, leaving a cached trace each) and only then 422'd. A window holding no whole period at a node's grain is **not** a coverage failure: that node gets `(grain, frame, None, None)` and is reported with a status below, exactly as before.
1. **Fit what's missing.** Probabilistic (non-formula, non-root) nodes in scope without a *usable* cached trace (`cached_fit_is_usable`, above) are fitted — skipped when their windows hold no whole period at their grain. The fit is cached under `(node, analysis_start)`, so a repeat analysis of the same window pays nothing. The write is unconditional and safe: a node reaches the loop only when nothing usable was cached, so the fit being stored is never worse than the one it replaces.
2. **Per-node attribution at the node's own grain.** Each node reads its snapped windows from `scoped`. Every record is built by **`_node_out(**fields)`**, which starts from a template with **every key present and null** and lets the caller override what it knows — so a node that was skipped or failed answers the same shape as one that was attributed, and consumers (the UI, the MCP compaction) branch on `status`, never on which keys happen to exist. Nodes report `status`, `status_reason`, `grain`, `effective_windows`, `baseline`, `actual`, `gap` (mean-per-period at the node's grain), `relative_change` (None if `|baseline| < 1e-12`), `ci_status`, `window_aggregate` + `window_aggregate_reason` (`rate_window_method`: `components` for a real `Σnum / Σden`, else `period_mean_none_exists` | `period_mean_undeclared` | `period_mean_weights_unavailable` — same arithmetic, three different facts, and the reason is the tree author's own words for the first. Both windows are asked and the fallback wins any disagreement, since a payload claiming `components` while one of its two numbers is a period mean would misdescribe its own arithmetic. `null` on a flow or a stock), plus:
   - **Formula node** → `attribution_method="shapley"`: the three-game decomposition, bootstrapped with the grain's block length (`BOOT_BLOCK`: day 7, week 4, month 2) for `ci_95`/`prob_same_direction`; single-period windows withhold CIs (`ci_status: "degenerate_single_period"`). Each contribution carries `decomposition: {means: {estimate, ci_95}, comovement: {estimate, ci_95}}` (parts sum to `estimate` exactly per replicate) and the node carries `interaction` (summed co-movement shift + CI) — the data behind the UI's Headline/Detailed views. `unexplained = gap − shapley gap` (measurement residual only) with `unexplained_status: "measured"` — **unless the node is derived**, in which case it is exactly `0.0` with `unexplained_status: "definitional"`: its series *is* the formula, so the residual is zero because nothing was checked, not because a check passed (roadmap 1.11a). Where the node is a `kind: rate` with `formula: num / den` over its declared denominator (`aggregates_from_components`), the window value is the formula of the window aggregates, so the decomposition is the window-means bridge alone: `aggregation: "components"`, and both the per-contribution `decomposition` and the node's `interaction` are **absent** rather than reported as zero.
   - **Probabilistic node** → `attribution_method="posterior"`: `arr = trace.posterior["beta_raw"].reshape(-1, n_parents)`; for parent `i`, `samples = arr[:, i] * bootstrapped parent delta` → `estimate` (mean), `ci_95` (2.5/97.5 pct), `prob_same_direction`, all through `stats.sample_summary` / `direction_fields` so a non-finite posterior is withheld whole (rule 3, grill 2026-10-05 L6: the branch used to take `samples.mean()` and bare percentiles, and summed `components[*]["estimate"]` — which `sample_summary` sets to `None` — into a TypeError). Any withheld term (a coefficient, a component, an intervention) sets the node's `ci_status: "nonfinite_posterior"` and withholds `unexplained` / `unexplained_status` with it. Window period-starts map to the fitted index via `steps_between(dates, fit.dates[0], grain)`; lagged parents measure their delta over windows shifted back by `shift_periods(·, −lag, grain)` (whole periods, correct across month/year bounds), and each lagged contribution (both attribution methods; `shapley_attribution` carries a top-level map) reports `lag` + `parent_windows` — the shifted `{reference, analysis}` windows, the dates to narrate the parent with and to reuse for follow-up analysis. Both keys are absent entirely on unlagged contributions, so unlagged responses are unchanged. Trend/seasonal deltas are reported in `components`. `unexplained = gap − Σ estimates − trend − seasonal`. Single-period windows flag `ci_status: "posterior_only_single_period"`. Posterior nodes also report `fit_window: {start, end, n_periods}` (what the model actually trained on — all loaded whole periods before `analysis_start`, never the reference window), `seasonality_warnings` (the fit's identifiability diagnostics, previously log-only), the S2 triple `khat` / `khat_status` / `khat_warnings` and the S4 triple `collinearity_status` / `collinearity` / `collinearity_warnings` (null on a node with fewer than two parents, where there is no split to be unstable) and the S3 triple `ppc_status` / `ppc` / `ppc_warnings` (on every fitted node — there is no parent-count floor, since misspecification is a property of the model rather than of the design); all are `null` on formula/root nodes. `dropped_parents` (issue #113) is `fit.dropped_parents or None`: the parents the fit left out for zero variance, each `{parent, reason}`. The posterior branch reads `beta_raw` against `fit.parents` — **not** `list(dag.predecessors(node))` — and iterates only those, so a dropped parent has no `contributions` row (absence means "not fitted", never zero) and its window-over-window movement, if any, is in `unexplained`. `_rank_causes` is unaffected: a node no hop reached is not listed.
   - **Interventions (roadmap S24).** A node is fitted when it has parents *or* declared interventions (a source node with a step has a term to learn). Its fit ends at `fit_ends[node] = _node_fit_end(defn, grain, analysis_start, snapped_an)` (the first half of `_fit_extension`, which also returns the names that moved it): `analysis_start` for every node except one declaring a `learn_from: window` intervention **the analysis window contains**, whose fit is extended through the analysis window's last whole period (a step whose snapped date is inside the window's whole periods) or `until` (a pulse that starts on or before the window's last whole period). A step dated before or after the window, and a pulse that starts after it, extend nothing (grill 2026-10-05 M3: the step branch was unconditional, so a year-old flip trained the node on every anomaly it was asked to explain). That value is the trace-cache key at the to-fit check, the fit and the read, so the three cannot disagree. Per fitted intervention (`fit.interventions`, the `beta_intervention_raw` axis): `window_delta = mean(indicator over AN periods) − mean(over REF periods)` via the same `intervention_indicator`, `samples = beta_intervention_raw[:, j] * window_delta` (posterior only — the dates are facts, nothing is bootstrapped), `sample_summary` + `direction_fields`; a zero delta is `estimate: 0, ci_95: None, ci_status: "indicator_unchanged"`, a non-finite posterior `ci_status: "nonfinite_posterior"` with the estimate withheld (rule 3). `unexplained` subtracts the intervention sum. The entries go on the node as `interventions` (with `claim` on a window-mode one), `fit.dropped_interventions` as `dropped_interventions`, and `fit_window.extended_for` is `_fit_extension(...)[1]` — exactly the interventions whose own rule moved the end past `analysis_start`, fitted or dropped, and `[]` whenever the fit did not see the analysis window. The trend delta reads the analysis window's own fitted states where the fit has them (`trend[:, min(t_an, T-1)]`), which is `trend[-1]` exactly on the default path. `_earliest_readable_reference` floors the default reference at a node's `fit_start`. Nothing reaches `ranked_causes`.
   - **Root node** → `attribution_method=None`, empty contributions, `unexplained=None`.
   - Every contribution carries `share_of_gap = estimate / gap` (None if `|gap| < 1e-12`).
3. **`ranked_causes`** (documented heuristic): `score[target]=1.0`, propagated in reverse topological order; `score[p] += score[c] * min(|share_of_gap|, 1.0)`. All scoped nodes except the target, sorted desc, each `{"metric", "score", "via"}`. Scores (not raw gaps) are the cross-grain-comparable quantity. ⚠️ The weight is `0.0 if share is None or not np.isfinite(share)`: a **non-finite share slips straight through `min(abs(share), 1.0)`** because NaN compares false against everything, and one NaN term then poisons the score of every ancestor above it — the whole ranking, from one node. An undefined share carries no evidence about influence, so it weighs nothing, exactly like the `None` case.

### `plan_rca_fits(...)` and `fit_rca_node(...)` — the planner, shared with the warm

`run_rca` resolves its windows, scopes every node's frame and lists the fits it needs (`(node, fit_end)` per probabilistic node without a usable cached trace) in `plan_rca_fits`, which returns an `RcaFitPlan`; each fit is then made by `fit_rca_node`, the one seeded `fit_metric` call. The plan also carries `fits` — the usable cached fits it found, by node, *held on the plan* — and `reference_before_fit`, the nodes whose reference window starts before `_first_fitted_period` (the node's `fit_start` cut, then its max-lag trim: the same two cuts `fit_metric` makes, also the floor `_earliest_readable_reference` applies). Those are never fitted and report `reference_before_fit_window`; the target's violation raises from the plan, before any fit (grill 2026-10-05 M2).

**`traces` is a write-through cache, never a run's working memory** (grill 2026-10-05 M1). `run_rca` and `run_scenario` each keep a local `fits: Dict[node, FitResult]` — the plan's cached fits plus the ones they make — and read only that; `traces` is read once, when the work list is built, and written once per new fit. The API's `traces` is a `TraceView` onto a bounded, process-wide `TraceStore`, so a run that read its own fit back could find it evicted (a scope with more fitted nodes than the byte budget, or another tree writing in between) and raised `KeyError`, an unhandled 500. Nothing global is held: the mapping lives and dies with the call.

**Every engine fit call site catches `rca.sampling_failures()`** — `ValueError`, `RuntimeError` and, by name, `pymc.sampling.parallel.ParallelSamplingError`, which subclasses neither and is what a chain dying in a multi-process NUTS run raises (grill 2026-10-05 L3). It is a function evaluated in the `except` clause, so the import stays lazy and survives the class moving. `run_rca` degrades the node to `fit_failed`; `run_scenario`, which cannot degrade one node, re-raises as the `ValueError` refusal the route already maps to 422, worded as a sampling failure rather than as a constant series. Both are their own functions so that `engine/warm.py` (roadmap 3.10, `BREAKDOWN_WARM=latest`) computes **exactly** the cache keys a real request will look up, from the same code. A second copy of the scoping rules could drift and warm fits nobody reads. `plan_warm_fits` asks `plan_rca_fits` about each metric's default analysis window (`grains.default_analysis_window`, the server-side mirror of `app.js`'s `DEFAULT_PRESET`) and deduplicates the keys. Running them is the API's job (`_warm_latest`): the tree lock is taken **per fit**, never for the whole warm, and each fit enters the cache through `TraceView.put_oldest`, so a warm can only ever evict warm fits.

Four properties of that runner are load-bearing, each one a defect in its first edition (grill 2026-10-05 M5):

- **One warm fit at a time in the whole process.** Every tree has its own task behind its own lock, so N loaded trees were N concurrent samplers (two measured on two trees). `WarmGate.lock` (`api/trees.py`, held on `app.state.warm_gate`, rebuilt per lifespan) admits one. It is process state for the reason the trace cap is — one per tree would bound nothing — and it is taken *outside* the tree's lock, so a tree waiting its turn holds nothing a person's request could queue behind.
- **It always ends in a status.** `_warm_latest` wraps `_warm_run`: a single fit's *refusal* (`refusal_message`, which includes a failed sampler) is recorded under `warm.failed` and skipped; anything else is logged with its traceback and sets `status: "failed"` with `error: "<Class>: <message>"`. Before the outer handler a `KeyError` ended the task unseen and `/meta` reported `running, done: 0` forever.
- **`EngineBusy` is waited out, not counted.** `_warm_step` retries a step that found the tree's guard held by an orphan, backing off from 1s to 30s (`_WARM_BUSY_BACKOFF`), with every lock released while it waits. The first edition recorded it under `failed` and counted the fit done — a fit reported as attempted that never started.
- **Shutdown does not wait for the fit in flight.** `lifespan` sets `WarmGate.stopping` (read before every step, so nothing new starts) and cancels the task. The fit itself runs through `_in_daemon_thread`, not `asyncio.to_thread`: the default executor's workers are joined on the way out — by `loop.shutdown_default_executor` and again by `concurrent.futures`' exit hook — so one background fit held `docker stop` for its whole length (7.5s against an 8s stub, minutes for a real one). A Python thread cannot be interrupted, so the honest statement of the bound is that the fit is **abandoned, not stopped**: nobody joins a daemon thread, it dies with the interpreter, its sampler children are `multiprocessing` daemons the parent terminates at exit, and its only output was a cache entry in a process that is exiting. A fit a *person* requested still uses `to_thread` and is still waited for — that is C41's orphan, a different trade.

`warm.status` is `planning` | `running` | `done` | `failed` | `stopped_cache_full` | `cancelled`.

### Per-node `status` — one bad node does not end the analysis

Every node in scope carries a `status`; anything other than `"ok"` reports the node **without attribution** and lets the rest of the tree through, with the engine's own diagnostic in **`status_reason`** (`null` when `ok`).

| `status` | Cause | What survives on the node |
|---|---|---|
| `ok` | — | everything |
| `window_shorter_than_grain` | the windows hold no whole period at the node's grain | `grain` only |
| `fit_failed` | the node's own `fit_metric` raised — the node's own series with **no variance across the fit window**, *every* parent held flat (the reason names them), or a window more than half undefined or below the observed-period floor (roadmap S21 fits through fewer undefined periods). A single flat parent no longer raises (issue #113): it is dropped and named on `dropped_parents` | `grain`, `effective_windows`, `baseline`, `actual`, `gap`, `relative_change` — these are read off the data, not the model, so only the attribution is missing |
| `attribution_failed` | `shapley_attribution` raised `NonFiniteAttribution` for this node (a zero denominator over these windows) | as above, plus `attribution_method` |
| `reference_before_fit_window` | the reference window starts before the node's first fitted period (`fit_start`, then the lag trim); decided in `plan_rca_fits`, so the node is never fitted. The target raises instead | as `fit_failed` |

Both new statuses replace a whole-analysis abort: **one unfittable node used to end the RCA and return nothing**. The `try` around `fit_metric` wraps that single call and nothing else, so unrelated failures elsewhere in the loop still surface; failures are collected into `fit_failures: Dict[str, str]` and consumed in the attribution loop.

**The RCA target is the exception for `attribution_failed`.** The whole response is about that node, so an empty answer for it is no answer at all — `NonFiniteAttribution` on the target is re-raised and becomes a 422 carrying the diagnostic.

### Accumulating stocks: replay, momentum, Shapley over paths (roadmap S26)

`run_rca` sends a node with `defn.accumulates` to `accumulation_attribution` (in `rca.py`; `plan_rca_fits` never fits it). It replays the identity over every period from the reference window's first to the analysis window's last, starting from the stock's level one period before the reference (`NonFiniteAttribution` if that level, or any path value in the span, is missing: `attribution_failed` below the target, 422 on it). `_replay_gap` computes `Σ weights[t]·S[t]` with `+1/n` over the analysis window and `−1/m` over the reference, so no `(coalitions × B × T)` path is held: Form F in closed form against the tent `cumsum(weights[::-1])[::-1]`, Form R by a loop over `T` vectorized over replicates. `_accumulation_shapley(players, value)` evaluates all `2^n` coalitions once and weights the marginals in closed form; it refuses `n > MAX_ACCUMULATION_PATHS` (10) with the intermediate-sum remedy and is probed by `tests/test_project_invariants.py` (rule 4). Momentum is `value(∅)` (every path at its reference value; an exit rate at `Σ(h·S[t−1])/ΣS[t−1]`), reported as `components.momentum`, never a player. The interval: block-bootstrap the reference periods jointly across paths (`N_BOOT` replicates, `BOOT_BLOCK[grain]`), recompute baselines, re-run every coalition. Point estimates are exact. The node record gains `accumulation` (form, flows, exit rate and its source, opening level, replayed gap, baselines, and in Form R the `steady_state()` equilibrium per window). `unexplained = gap − replayed`, `"definitional"` with an implied exit rate. `_rank_causes` scores an accumulating stock by `score × (1 − Σ hop weights of its paths)`, because a node's score includes its parents' and the stock would otherwise outrank the exit rate that moved it. `_earliest_readable_reference` treats an accumulating node like a lag of 1, so the default reference leaves room for the opening level.

At load, `loading.derive_exit_rate` computes the exit rate (`Σ outflows / S[t−1]`, or implied `(S[t−1] + Σ inflows − S[t]) / S[t−1]`; NaN where `S[t−1]` is 0 or absent, never filled) and `fetch_all_metrics` sets `GrainedData.denominator_lag_of[h] = 1`, which `weights_for` honours, so every window aggregate of `h` is `Σ outflow / Σ S[t−1]`. `check_accumulations` warns (worst periods named) when the identity's mean residual exceeds `IDENTITY_DRIFT` of the gross flow, or any one period's exceeds `IDENTITY_BREAK` of the mean gross flow (a short break the average cannot see), or when an implied exit rate leaves `[0, 1]`; `stock_period_problems` adds `accumulation_mismatches` for a `count_distinct` fold (C66 accepts it; the identity does not close). `fit_metric` on an accumulating stock fits the identity's residual by restating it as a fetched formula node with the previous level as a column (`_accumulation_residual_frame`), and refuses an implied Form R stock (zero residual by construction). `simulate.run_scenario` propagates a Form R stock to its Little's-law steady state (`_steady_level`), attaches `steady_state` and a `time_to_equilibrium` warning, and refuses (`_refuse_stock_without_steady_state`) a scenario that moves a Form F stock's flows. The mock generates stocks that obey their own identity (`MockDataFetcher._mock_accumulation`).

### `ci_status`

Independent of `status`, and reported per node:

| `ci_status` | Meaning |
|---|---|
| `ok` | intervals computed normally |
| `degenerate_single_period` | formula node, single-period window — the block bootstrap would return identical replicates, so intervals are withheld rather than reported at a falsely-zero width |
| `posterior_only_single_period` | the same for a posterior node: coefficient uncertainty remains, the window-sampling component is absent |
| `nonfinite_posterior` | a posterior node with a non-finite term (coefficient, trend/seasonal, intervention): that term's `estimate`/`ci_95`/`share_of_gap`/`prob_same_direction` are null and so are the node's `unexplained` and `unexplained_status`. Outranks the other posterior statuses — it is the only one under which a point estimate is missing |
| `nonfinite_bootstrap_replicates` | at least one interval on this node was computed from a **subset** of the replicates, or withheld because fewer than `_MIN_CI_REPLICATES = 100` survived |

`nonfinite_bootstrap_replicates` exists because individual replicates can come out non-finite where the *exact* decomposition did not — a resampled denominator mean can land on ~0 even when no single period is zero. NaN propagates through `np.percentile` into Starlette's `allow_nan=False` encoder as an unhandled 500 (and into `null`s over MCP), so the `_finite`/`_ci` helpers drop those replicates and report on what survives, withholding the interval entirely if too few do — the same posture as `slices._excess_fields` and as `single_period`. **The point estimates are unaffected**: they are the exact Shapley values, never bootstrap means. `prob_same_direction` is computed over the surviving replicates too, or `None` when the interval was withheld.

**No direction probability is published at exactly 1.** `rca.prob_same_direction(samples, n_effective=None)` is the one estimator behind all three of them — `prob_same_direction` (both attribution paths), `slices.prob_concentrated`, `simulate.prob_direction` — and it caps a saturated count at the resolution the sample actually has, `1 − 1/n`. A proportion over `_N_BOOT = 500` replicates has nothing between 0.998 and 1, so `1.00` was the estimator running out of resolution rendered as certainty, most often exactly where the evidence was thinnest. `direction_fields(samples, key, n_effective)` builds the payload pair: the capped value plus `<key>_censored: true`, present only when it saturated (the `lag`/`parent_windows` idiom), so uncensored responses are byte-identical to before and both renderers can print the bound (`>99.8%`) rather than a value. `n_effective` is the coarser factor where the sample size overstates the information: the posterior path passes `_N_BOOT` (its `samples` is one value per posterior draw, but the window delta multiplying them takes only 500 distinct values), and `run_scenario` passes the smallest posterior draw count behind any propagated coefficient (`beta_draws` resamples *with replacement*, so 2,000 draws from a 500-draw fit add no information about the sign). A sample with no spread at all is exempt and keeps its honest `1.0` — an exact propagation through an identity from a pinned intervention is not an estimate of a proportion.

`window_mean(data, col, start, end)` is the shared helper (inclusive bounds; raises on empty window).

Response contract: `{"target", "reference_window", "analysis_window", "reference_defaulted", "nodes", "ranked_causes"}` — the top level echoes the *resolved* windows (identical to the requested ones when both refs were passed); snapped ones are per-node.

---

## `engine/slices.py`

### `slice_attribution(defn, dimension, sliced, unsliced, reference_start, reference_end, analysis_start, analysis_end, weight_sliced=None)`

Attributes one metric's window-over-window gap across the values of one declared dimension (behind `POST /rca/{name}/slices` and the MCP `slice_metric` tool). **Pure — no I/O**: the caller (the API's `_run_slice`) fetches the long-format frames and passes them in, so the stateless-engine rule holds; the endpoint owns the read-through `app.state.slice_cache`.

Closed forms, not coalition enumeration (the module docstring states the Shapley equivalences):

- **Flows/stocks** (`attribution_method: "slice_sum"`): the sum identity is linear, so per-slice attribution collapses to `contribution_g = mean_an(x_g) − mean_ref(x_g)`, summing exactly to the sliced gap.
- **Rates** (`"slice_blend"`, requires `weight_sliced` — the `weight` metric sliced the same way): exact symmetric Bennet split per slice at the window-aggregate level, `within_g = s̄·Δr` + `mix_g = r̄·Δs`, summing exactly to the blended gap; `mix_total` is the composition-effect line (mix shares sum to zero), built by `_mix_total` as `{estimate, ci_95, ci_status}`: `estimate` is the exact `mix.sum()` in every case (the C3 policy — points are exact, the bootstrap supplies intervals), and the interval is over the replicates in which both windows resampled some weight. `_bennet` turns a NaN term into 0.0, which is right for a slice absent from both windows and wrong for a replicate with no blend at all, so those are filtered on the shares before summarising; `ci_status` is the tree's vocabulary (`nonfinite_bootstrap_replicates` when any were dropped, with `ci_95: null` when fewer than `MIN_CI_REPLICATES` survive). A slice with zero weight in one window keeps its other window's rate, so a new/vanished slice flows entirely through mix.

Ranking is by **excess concentration**: `excess_g = contribution_g − baseline_share_g × gap` (Σ excess = 0), with `ci_95`/`prob_concentrated`/`noise_level` from the same seeded circular moving-block bootstrap as RCA (`_block_bootstrap_indices`, `BOOT_BLOCK`, joint resampling across slices; single-period windows withhold CIs via `ci_status`). Cardinality: top-`top_k` by mean |value| (or the `values` pin-list), rest folded into a full `__other__` row (sum of *fetched* non-top slices — never `unsliced − Σ topK`); hard cap 100 distinct values. **Where the fold happens is the provider's call (roadmap C32).** `_select_slices` treats a column already named `__other__` as a provider's own roll-up — never a candidate, always folded into the same `__other__` — so a frame the warehouse folded and a frame fetched whole meet in one column. The frame says which it was in `df.attrs["slice_rollup"]` (`data_fetch.SLICE_ROLLUP`): `{where: sql, n_distinct, n_folded}` feeds the cardinality gate and `n_values`, anything else means the engine folded. The API's `_run_slice` builds the `SliceSelection` (`top_k`, `values`, the two grain-snapped windows — exactly `all_dates`), asks the fetcher `slice_rollup_refusal(metric, dimension, kind, weight)` once so a rate and its weight fold the same slices, keys the slice cache on the selection, and publishes `rollup` with the refusal sentence as `reason` when the fold was client-side. `dbt_sql._rolled_up` is the SQL half: rank by Σ|value| inside the rank windows (a ratio by Σden), keep every slice within 1e-9 of the k-th volume so the client breaks ties with its own arithmetic and name order, fold the rest as SUM (Σnum / Σden, 0 where Σden is 0, for a ratio), and return the kept rows with the dimension's raw value plus `bd_other`/`bd_n_distinct`/`bd_n_folded`, which `DbtDataFetcher.fetch_metric_sliced` turns into `__other__` and the attribute. Refused, by name: stocks (forward-filled before ranking), rates not bound as `agg: ratio`, and rates whose `weight` is not structurally the ratio's denominator (`_weight_is_denominator`). `SnapshotFetcher` serves a whole-frame hit as stored (attribute `where: client`, reason names the snapshot) and never writes a rolled frame; `BREAKDOWN_SLICE_ROLLUP=client` turns the pushdown off. `tests/test_slice_rollup.py` runs both paths on the same DuckDB data and asserts frame and result equality, including ties, pins, a NULL slice and the ratio fold. A `reconciliation` block compares Σ slices (or the per-date weighted blend) against the metric's own series — `"discrepant"` above 0.5% of |baseline| is a caveat, never a silent correction. Windows snap per the metric's grain exactly as in RCA; slicing a lagged parent means the caller passes the parent's lag-shifted windows.

The **headline verdict** is decided once, in `_localization`, and published as `localization` (`"localized"` | `"long_tail"` | `"not_localized"`) plus `localization_threshold` and the older boolean `localized`; the UI, MCP's `compact_slice` and the demo suite's `ui_localized` all read those fields rather than re-deriving the rule, which is what C24 was. Two gates, not one: the leader must clear `localization_threshold` (0.25) of the gap with its evidence intact (not `noise_level`, `share_of_gap`/`baseline_share` not withheld), **and** it must be a value someone declared. `__other__` clearing the bar is `long_tail` instead — the tail really moved, so suppressing it to `not_localized` would understate, but it is the roll-up of the values nobody enumerated, so naming it as the culprit points the reader at a segment that does not exist (roadmap 2.21). A verdict whose next move is a *setting* rather than a segment has to name the setting, so `long_tail` also publishes `localization_remedy` (raise `top_k`, pin `values:`, or slice another dimension) — one sentence, in the same dict, rendered by the panel and read by an agent. Deliberately not a caveat: the panel already prints the verdict, and the same paragraph twice on one screen reads as two findings. `localized` stays the narrow "may I print *X carries N% of the gap*?" boolean and is therefore `false` under `long_tail`: a consumer written before 2.21 is restrained rather than misled.

---

## `engine/simulate.py`

### `run_scenario(dag, data, traces, scenario, inference_method="nuts", draws=NUTS_DRAWS, n_draws=2000)`

Do-operator what-if behind `POST /simulate` and the MCP `run_whatif` tool. A `ScenarioRequest` carries `interventions` (set/delta/pct on a node — do-operator: severs inbound influence), `assumptions` (user-stated Normal effect ranges on edges the tree doesn't encode, central-90% `[low, high]` convention), and `levers` (display metadata only — no dynamics in v1). Steady-state deltas propagate per-draw through the affected downstream subgraph in topological order — draw index preserved end-to-end, so an optimistic coefficient draw stays optimistic through every hop — with an exact Shapley decomposition over sources (each intervention/assumption) using point means. Cross-grain edges scale deltas by the edge's periods-per-period factor.

**Fitted mode** (`data` present): baselines are `window_mean` over `baseline_start/end` (required; whole periods at each node's grain, no whole period → `ValueError`); coefficient draws index each needed node's `beta_raw` posterior, fit on demand with `inference_method` (default `nuts`, same reuse rule as `run_rca`) into the caller's `traces` cache (keyed `(node, fit_end)`, `fit_end = baseline_end + 1 day`, or the full-window `None` key when the baseline runs to the data edge). Extrapolation honesty flags compare simulated levels against full-history min/max and ±2σ. **The `non_physical` flag is separate and structural** (roadmap C26): `_non_physical_warning` is the one place a simulated value is called impossible, and it reads `_STRUCTURAL_BOUNDS` — today `share: true` → `[0, 1]` — before falling back to the conservative historical floor (`simulated < 0` on a metric whose `hist_min >= 0`). The declared bound applies on *both* sides and in *both* modes and never touches `hist`; the historical floor is an inference about the sample and deliberately has no ceiling counterpart, because "never observed above X" is `extrapolation`'s claim, not this one. `share` cannot be read off `denominator` — `average_order_value` declares one and is ~$182 an order — nor off `format.style: percent` (net dollar retention exceeds 100% by design) nor off `plausible` (which means plausible, not possible); the enumeration and its two-sidedness are pinned in `tests/test_project_invariants.py`.

**Cold-start mode** (`data=None` — a tree with no data): the same machinery with zero rows. Baselines come from each node's asserted `baseline` declaration — sampled `Normal(mu, (high−low)/2z₉₀)` per non-formula node, formula nodes derived per-draw from parents in topological order so identities hold under the stated beliefs; `beta_raw` is sampled directly from each edge's YAML prior in business units (`_sample_prior`, with analytic `_prior_mean` for the Shapley point pass) — the `x_std/y_std` rescaling exists only to reach normalized space for fitting, so with nothing to fit the prior IS the coefficient distribution. Extrapolation flags come from declared `plausible` bounds (no bounds → no flag). The scenario must omit `baseline_start/end`; `traces` is untouched. `validate_cold_start(dag) -> List[str]` returns every blocker — a non-formula node without `baseline`, a probabilistic edge without an explicit prior (the fitted-mode `Normal(0, 1)` fallback is meaningless with no data to set the scale) — and `run_scenario` raises on a non-empty list.

Response contract: `{"mode": "fitted"|"cold_start", "baseline_window" (null in cold-start mode), "n_draws", "seed", "sources", "nodes", "warnings", "caveats"}`. Per-node: `status` (`baseline`|`affected`|`intervened`), `baseline`, `simulated`, `delta: {estimate, ci_95}`, `relative_delta`, `prob_direction`, `fit_quality`, `khat_status`, `khat_warnings` (both null on the NUTS default), `collinearity_status`, `collinearity_warnings` (roadmap S4, null below two parents — a scenario is a *lever*, and one the fit cannot separate from its neighbour is not one you can pull alone), `ppc_status`, `ppc_warnings` (roadmap S3 — a lever whose model cannot reproduce its own history is not one whose magnitude means anything), `extrapolation`, `non_physical` (bool — the sentence for it lives once, in `warnings`, keyed by metric), `contributions`; cold-start mode adds `baseline_ci_95` (null for point baselines) and swaps `CAVEATS` for `COLD_START_CAVEATS`. Seeded rng (`seed: 0`) with fixed draw order — identical calls are byte-identical.

Coefficients are read against **`beta_axis[node]`** — the fit's own `parents` list in fitted mode, the DAG's in cold start — never `list(dag.predecessors(node))` directly, because a fit that dropped a constant parent (issue #113) has one column fewer than the DAG has parents. A scenario whose affected cone includes a dropped parent of a fitted node is refused by name (`ValueError` → 422), the same policy as the fit-raised refusal beside it: propagating zero across an edge with no coefficient would be a confident wrong number on every node downstream. A dropped parent outside the cone is harmless and ignored.

---

## `cli.py` (+ `doctor.py`)

`cli.py` is the console entry point (`[project.scripts] breakdown = "breakdown.cli:main"`; repo-root `main.py` is a shim to it). `serve` translates flags to the env vars below and calls `uvicorn.run` — host defaults to `127.0.0.1` and reload is **off** unless `--reload` (dev). It also exports `BREAKDOWN_PORT`/`BREAKDOWN_HOST` (MCP deep links + transport security). `doctor` runs `doctor.run_doctor(tree)` → `print_report` → exit code. `check` runs `check.run_check(path, default_tree)` → the same `print_report` → exit code.

`check.py` (issue #117) answers *would `serve` accept this tree?* without serving: `discover_trees` → `parse_tree` (the failure-soft server parse, so the message is the server's) → `resolve_default` → `_pre_fetch_load_error`, which mirrors `load_tree` up to its first provider call (extra installed, warehouse `sql` present, `validate_cold_start`). A refusal added to `load_tree` before the fetch belongs there too. It is a separate command rather than `doctor --offline` because the two answer different questions with different exit contracts: `doctor` fails an unanswered rate denominator (trust gate), `serve` warns and starts, and `check` follows `serve` — it warns, and points at `doctor`. Nothing that needs data (window coverage, the per-grain join, identities, fit readiness) is in scope; the docstring says so.

`doctor.py` walks the provider auth chain as `CheckResult`s (`pass`/`fail`/`skip` + copy-paste remediation): tree file → raw YAML → unset `${VAR}` scan (via `parser._ENV_REF`, before the full parse would abort on the first one) → `Parser` parse → per-provider chain (`warehouse`: auth mode / CLI / profile host / `_connect()` + `USE` / per-metric `fetch_metric` over a 7-day probe window; `cloud`: config fields, `client.metrics()` inside a session — one call that proves token + cell host + environment + SL credential mapping — then tree `source`s ⊆ SL metrics; `local`: `mf` on PATH, `dbt_project.yml`, `mf list metrics`; `dbt` and `duckdb`: their own chains above, sharing `_check_bindings`; `none`: `validate_cold_start(dag)` — no connection to prove, readiness means every baseline/edge-prior belief is declared, same check the server runs at startup). A final **fit readiness** check (`check_fit_readiness`) runs when both dates are explicit (the default 7-day probe window would always fail it): per-metric whole-period counts over the window vs `model.MIN_FIT_PERIODS`, through the real fetcher path — the graduation report for a tree migrating from cold start to fitted. Skipped for `provider: none`, without an explicit window, or when provider checks failed. All checks run; failed prerequisites mark dependents `skip`. Connection logic is the real fetchers' — never a duplicate.

**A check that found no rows did not pass** (grill 2026-10-05 H3). `count(*) == count(distinct key)` holds over nothing and a query that returns nothing "runs", so a window that missed the data altogether used to pass `grain claims hold` and `metric sql runs`. `_check_bindings` now reads the row count each one already had: `check_grain` returns it, and `_counting_rows` wraps the fetcher's `_query` for the duration of one `fetch_metric`, because the aligned frame cannot say (an empty flow is filled to zeros across the window) and the raw one can. When *every* relation is empty the result is `_nothing_to_check`: a **fail** if the window was the operator's own (`explicit_window`, threaded from `run_doctor` — flags or the `BREAKDOWN_*_DATE` pair), since that is the window the server will load, and a **skip** carrying the reason and the command when it was doctor's seven-day default, since a tree over last year's export or a monthly mart mid-month is simply not in it and failing would break every such CI gate. When only some are empty the check **warns** and names them. `check_warehouse` is not covered: `WarehouseDataFetcher` has no `_query` seam to count through.

---

## `api/main.py`

### Startup configuration (env vars, set by `breakdown serve` flags)

| Env var | CLI flag | Default |
|---------|----------|---------|
| `BREAKDOWN_TREE` | `--tree` | bundled `breakdown/examples/jaffle_shop_tree.yml` |
| `BREAKDOWN_DEFAULT_TREE` | `--default-tree` | the only tree, else the alphabetically first |
| `BREAKDOWN_EAGER` | `--eager` | unset (a directory of trees loads lazily) |
| `BREAKDOWN_START_DATE` | `--start-date` | `2024-01-01` |
| `BREAKDOWN_END_DATE` | `--end-date` | `2024-04-09` |
| `BREAKDOWN_HOST` / `BREAKDOWN_PORT` | `--host` / `--port` | `127.0.0.1` / `9090` (also read by MCP deep links + transport security) |
| `BREAKDOWN_SNAPSHOT_DIR` | `--snapshot-dir` / `--no-snapshots` | tree-adjacent `.breakdown/snapshots`; `"off"` disables |
| `BREAKDOWN_REFRESH` | `--refresh` | unset (skip snapshot reads for one pass, still write) |

Not settable from a flag — deployment concerns with no laptop equivalent:

| Env var | Default | Read by |
|---------|---------|---------|
| `BREAKDOWN_API_TOKEN` | unset | the bearer gate (below) and `/dag`'s `sql`/`bind` redaction |
| `BREAKDOWN_REQUIRE_AUTH` | unset | the bearer gate — extends it from `/mcp` to every non-open route |
| `BREAKDOWN_MAX_TRACE_BYTES` | `512 * 1024 * 1024` | `trees._byte_budget()`; `0` disables the byte bound, leaving only the entry count |
| `BREAKDOWN_PUBLIC_URL` | `http://127.0.0.1:$BREAKDOWN_PORT` | `mcp/shaping.py`'s deep links |

Dates are validated (ISO format, start ≤ end) both at the CLI and in `lifespan`. `load_tree(tree)` builds the fetcher from the tree's `provider` config and fetches every metric for the window **at its declared grain/kind**, assembling per-grain frames via `build_grained` (an **outer** join on `date` within each grain only — a monthly metric no longer drops daily rows tree-wide, and since per-metric windows a short series no longer narrows its siblings either). For `local`/`cloud` the queried metric name is the last segment of `source`, renamed to the tree `name`; mock generates by tree name directly.

**A stock is never added up over a period by its provider (roadmap C66, 2026-11-23).** `kind` governs aggregation only inside `resample_up`; a node's own series is asked of the provider at the node's grain, and the provider folds the source's rows by the *measure's* aggregation — a weekly `SUM(mrr)` over a daily snapshot table was seven days of MRR, silently, on `dbt`/`duckdb` (generated SQL) and `local` (MetricFlow; measured ~7.2–8.1x on the Meridian scenario tree's `open_deals` / `open_pipeline_value`). `fetch_all_metrics` now calls `loading.refuse_stock_period_folds(config)` before its first fetch, and `breakdown check` (`_pre_fetch_load_error`) and `doctor` (`_check_stock_period_folds`, a tree check never downgraded by snapshot coverage) call the same `stock_period_problems`. The policy is one table, `grains.STOCK_PERIOD_FOLDS` (agg → None if a stock may be folded by it: `last`, `count_distinct`; else the reason), applied by `grains.stock_period_refusal` whenever the source grain is finer than the node's. How the fold is known is per provider, in `loading.STOCK_FOLD_SOURCES`: `binding` (`duckdb`, `dbt`: `BindingSpec.agg` + the new `BindingSpec.time_grain`, default `day`, which the bridge fills from the manifest's `time_granularity`), `manifest` (`local`: `dbt_bridge.period_fold` reads the measure's agg, its `non_additive_dimension` — `max` is a closing snapshot — and its time granularity; a derived metric folds as its worst input), `unverifiable` (`cloud`, and `local` with no manifest on disk: a WARNING per coarse stock, a `[WARN]` on `check`, rather than a refusal that would also refuse correct `count_distinct`/semi-additive metrics with no remedy that keeps their meaning), and three that fold nothing (`warehouse` — the author's SQL returns the finished series; `mock`; `none`). `test_project_invariants.py` enumerates `parser.PROVIDER_TYPES` against the table and drives every folding provider with a summed week stock, enumerates every aggregation (binding, bridge, MetricFlow) against `STOCK_PERIOD_FOLDS`, and checks the gates call it before the first fetch. Found with it: `dbt_manifest.Measure` did not model the classic spec's `non_additive_dimension`, so a classic-spec balance measure bound as a plain `sum`; it is now modelled and skipped by the bridge exactly as the new spec's copy is. Not built: `agg: last` (the per-period last-snapshot window), which would turn the refusal into a third remedy.

`build_grained` requires each metric's own frame to be a **gap-free run of periods** (`_check_contiguous`, grain-aware via `_FREQ`, run per metric *before* the join), raising with up to 10 named missing dates plus a count; the grain frame is then reindexed onto the full run from the earliest start to the latest end, so it is gap-free by construction and a metric is `NaN` outside its own range. This is not tidiness: everything downstream indexes by position — the model's `t = arange(len(y))` dates the rows, lags shift by *rows*, and the bootstrap resamples contiguous runs — so a hole compresses the calendar and silently shifts every date rather than failing.

**Per-metric windows (GitHub #112, 2026-09-15): each metric keeps its own range, and a short series bounds only the analyses that read it.** The within-grain join was inner until then, so a series shorter than its siblings at either end bounded the shared frame for every metric at the grain — a frozen ad feed clipped a production tree's day grain to one period, the tree loaded, `/health` was ok, and every RCA failed later with "reference window not fully covered" (#121 named the metric; this made the clip unnecessary). Now `build_grained` outer-joins, records each metric's own first and last period on `GrainedData.span_of`, and `series(m)` slices the grain frame to that range, so no consumer of a series ever sees the `NaN` outside it. `fit_frame` keeps its inner join, and that is now the *only* inner join in the pipeline: a fit's window is the intersection of the node's range and its parents' — `MIN_FIT_PERIODS` is counted on it, `FitResult.dates` records it, the RCA node payload's `fit_window` and `GET /metrics/{name}`'s new `fit_window` report it. `derive_series` already inner-joined its parents, so a derived formula node is undefined outside the range every input covers (roadmap 1.11's representation, not a zero). RCA's `_validate_coverage` names the series that stop short of a window (`GrainedData.spans_at`), so the refusal reads "`paid_spend` runs [06-01, 08-08]" rather than citing the grain; a target that does not read the short metric is unaffected, and its payload is byte-identical to the same tree with the feed intact. What is left to disclose is narrower and still worth it: `_report_short_series` logs **one WARNING per grain** naming every metric that stops before the grain's reach, its edge and the periods short, and records the same onto `GrainedData.short_series` (`{grain: {trailing | leading: {reach, short: {metric: {ends | starts, periods}}}}}`, JSON-safe, `{}` when clean), which `/meta` and `/health` carry always and MCP `get_tree` only when non-empty. Nothing is filled: rule 1, the boundary naming what is absent rather than approximating it. `_data_through` (the tree-wide as-of date on `/health`, the node cards and the goal progress) stays the *min* of the metrics' edges on purpose — a stale feed is what a monitor is there to catch — and `/health` now names the metric holding it there (`data_through_bounded_by`); `/meta` adds `data_from` per metric as the other end of its range. The leading-gap *fill* in `_align_to_spine` (C18) used to rest partly on the inner join — trimming one node's leading run would have deleted those periods for every sibling — and now rests on its first argument alone; whether to trim instead is an open policy question, noted in that docstring.

**A `sparse: true` flow is filled at every edge by declaration, and the fill is recorded** (`_align_to_spine(..., sparse=True)`, GitHub #112's third suggestion). The declaration is a `MetricDefinition` field, refused by the parser on a stock, a rate or a derived node, and reaches the alignment contract as an opt-in keyword on `fetch_metric` — sent only when set (`sparse_kw`), so every stub and third-party fetcher keeps the signature it had. Under it the trailing run is filled rather than trimmed, and the leading/interior fills are counted rather than warned about as invented: the returned frame carries `attrs["sparse_fill"]` (`first_row`, `last_row`, per-edge counts, `whole_window` for a no-rows source, `filled`), `_align_to_spine` logs one INFO line per metric, and `fetch_all_metrics` lifts the records where `filled > 0` onto `GrainedData.sparse_fills`, which `/meta`, `/health` and MCP `get_tree` hand over verbatim beside `short_series`. `SnapshotFetcher` applies the flag on read too (`_realign_snapshot`), so a pre-declaration snapshot fills its tail on the next load; a snapshot written with the fill stores those zeros as rows and needs a refresh if the flag is removed. The fill is attributable by design — a tail of declared zeros is what a stale feed on the same metric would look like, and `last_row` is what lets a reader tell them apart.

**Two checks run over the loaded data, once, before anything is served.** `_check_identities` compares every *fetched* formula node against its own identity over the whole loaded window (derived nodes are skipped — there is nothing to check them against), warning above `_IDENTITY_DRIFT = 0.01` of the node's level; `unexplained` reports the same thing, but only for the windows somebody happens to analyse. `_check_declared_shares` (roadmap C26) is the same idea for `share: true`: the declaration is what lets a what-if call a value *impossible*, so a wrong one is a confident refusal of a possible scenario — and if the node's own loaded history already leaves `[0, 1]`, the log says so and names the range. Neither refuses. Both are the author's disagreement to resolve, and the parser cannot know which side is wrong.

**Cold-start startup (`provider: none`):** `load_tree` fetches nothing — the tree's `data` stays `None` with no `startup_error`; a stated mode, not degraded. Readiness is checked up front (`validate_cold_start`); missing declarations raise into the degraded path with the full blocker list. Time-series routes (`/series`, `/analyze`, `/shapley`, `/rca`) reject via `_require_data` (422 pointing at `/simulate`); `/meta` reports `mode: "cold_start"` with null window; `/metrics/{name}` serves the definition with an empty series; `/simulate` passes `data=None` through to the engine's cold-start branch unchanged.

**Startup cost and the deferred inference stack.** `pymc`/`arviz`/`pytensor` are imported *inside* the five functions in `engine/model.py` that use them, never at module scope, because `engine.model` sits on `api.main`'s import path and those three are ~80% of the process's import time (2.2s of 2.5s locally). Uvicorn cannot bind the port until module import finishes, so on a shared-CPU VM that was a ~43s boot — past the point where Fly's proxy gives up and returns **503**, which is how the public demo greeted the first visitor after every idle period. Deferring them takes local `import breakdown.api.main` to ~1.0s. `lifespan` then starts a daemon thread running `warm_inference_imports()` *after* the data load, so the cost lands between the page rendering and the first analysis rather than on the first *Run analysis* click — moving it there would have been worse than the slow boot. Three tests pin the arrangement (`test_api_import_does_not_load_pymc`, `test_warm_inference_imports_actually_loads_the_stack`, `test_lifespan_warms_the_inference_stack_in_the_background`); one convenient top-level `import pymc` silently undoes it. `_PRIOR_DISTRIBUTIONS` is a frozenset of *names* rather than PyMC classes for the same reason, resolved via `getattr(pm, ...)` at its one call site.

**The forkserver preload.** `warm_inference_imports()` also calls `preload_forkserver_modules()`, and so does `fit_metric` just before `pm.sample`. Python 3.14 made `forkserver` the Linux default start method, and PyMC runs each chain in its own process, so without a preload every fit re-imports `pymc` once per chain — CI measured 3.14 at 2-3x the 3.13 fit time on identical packages, and ~1.45x with `pymc` preloaded (PR #111, 2026-09-02; the remainder is pickling the step method to the workers, which `fork` never had to do). `fork` was not restored because Python left it for real deadlock reasons in multi-threaded parents, and the API fits under `to_thread`. The preload list is read once, when the forkserver starts, which is why both call sites exist: the server's warm-up comes first in production, and the pre-sample call covers the CLI, tests and anything else that fits without a lifespan. `test_warm_inference_imports_preloads_pymc_into_the_forkserver` pins it.

**Degraded startup:** the parse and the load are each wrapped in a try/except, and the failure is recorded **per tree** on `TreeState.load_error`. The app still serves — that tree's data routes reject via `_require_ready` (503 with the error + a `breakdown doctor` hint; the error is the raw text only for a caller `_sees_protected` admits, its classification otherwise — below), MCP tools reject the same way in `_state()`, the UI shows a banner, and *the other trees are unaffected*. `/ui`, `/`, `/trees` and `/health` keep working; a container never crash-loops on a bad token. A failure with no tree to hang it on — `--tree` naming nothing loadable — is the one global case (`app.state.discovery_error`), and then `_tree()` 503s rather than 404ing, since "there is no tree" is not "you asked for the wrong one". Per-metric diagnosis is deliberately not here — that's `doctor.py`'s job.

Static files and the default tree resolve via `importlib.resources` (`files("breakdown")`), not repo-relative paths, so an installed wheel behaves like a checkout.

### The bearer-token gate (`bearer_token` middleware)

Two levels, both opt-in through the environment, both enforced in **one HTTP middleware** rather than per route.

- **`BREAKDOWN_API_TOKEN` alone gates `/mcp`.** The MCP endpoint runs whole analyses, so exposing it off loopback without a gate hands anyone who finds the URL the tree and its data. Unset (the laptop default) keeps the loopback workflow friction-free; set closes that one surface and nothing else, which is what existing deployments already depend on.
- **`BREAKDOWN_REQUIRE_AUTH` extends the same check to every route** but `_OPEN_PATHS`/`_OPEN_PREFIXES`.

**Gating in the middleware rather than per route is what keeps the two mounts from drifting.** The router is included twice (bare and under `/trees/{tree_id}`), but the middleware sees one *resolved* path — so an alias cannot be gated differently from the route it aliases. A test enumerates every data route in both mounts against exactly that risk.

Four details are load-bearing:

- **The open list is an *allow*-list, so the gate fails closed.** `_OPEN_PATHS = {"/", "/health", "/manifest"}` and `_OPEN_PREFIXES = ("/ui",)`; a route added tomorrow is gated by default rather than open until someone remembers it. That is why `/openapi.json` and `/docs` are gated. `/health` is open because `compose.yaml`'s healthcheck calls it with no credentials and orchestrators can't present one — gating it makes a correctly configured deployment look dead. `/ui` is a JS bundle, not data; its **fetches** are gated, which is the intended consequence: this mode assumes a reverse proxy injecting the header, or an operator who accepts that the browser needs one. A login, a cookie or a token-in-the-URL would be hosted mode (roadmap 3.5) and is deliberately not built here.
- **`_under(path, prefix)` matches on path-segment boundaries.** `path.startswith("/mcp")` also matches `/mcphony`, which is the wrong shape of test for a security decision even when no such route exists today: the day someone adds `/metadata`, a `startswith("/meta")` open-list would hand it out. Only `/mcp` itself and genuine children match.
- **`_require_auth()` treats anything but an explicit off as on.** `_AUTH_OFF_VALUES = {"", "0", "false", "no", "off"}`, compared case-insensitively after stripping — so `BREAKDOWN_REQUIRE_AUTH=ture` closes the door rather than opening it.
- **A refusal is `_unauthorized()`: 401, `WWW-Authenticate: Bearer realm="breakdown"`, and a `detail` that says which thing went wrong.** RFC 6750 reserves the `error` attribute for the case where credentials were presented, so `error="invalid_token"` appears only then, and the body distinguishes *no Authorization header reached the server* from *the token does not match*. The distinction is the diagnostic: a client whose header was stripped in transit (a proxy, a redirect it followed) should be told no token arrived, not sent off to rotate a token the server never saw (#116).
- **`_presents_token` compares *bytes*, not `str`.** `hmac.compare_digest` raises `TypeError` on a `str` containing non-ASCII, so a header of `Bearer sécret` used to be a **500 from inside the middleware** rather than the 401 every other wrong token gets — a trivially reachable error-page-vs-401 oracle. Starlette decodes header values latin-1 (HTTP's byte-to-str mapping), so latin-1 is the exact inverse and round-trips the bytes the client actually sent; the token comes from the environment, which Python decoded utf-8. A value that cannot round-trip is not a token we issued, so it compares as empty rather than raising — still one constant-time comparison, on the same path.

**`_auth_config_error()` names the one configuration that must not be served:** `BREAKDOWN_REQUIRE_AUTH` set with no `BREAKDOWN_API_TOKEN` would check every request against an empty secret and pass everything — it fails *open*. So non-open routes return **503**, `lifespan` records it on `app.state.auth_error` and logs it loudly, and `startup_error` reads it so `/health` reports `degraded` with the reason. Same degraded-startup discipline as a bad provider credential: loud, diagnosable, not a crash-loop with the reason only in a log that scrolled past.

`app.state.startup_error` is consequently a **three-way** composite, in this order: `auth_error` (the operator must fix this before anything else the process says about itself matters) → `discovery_error` (`--tree` named nothing loadable, so there is no tree to hang it on) → the default tree's own `load_error`.

**Redaction is separate from the flag, and it is one predicate.** `_sees_protected(request)` — no token configured, or the request presents it — decides everything a configured token hides on a route that stays open. It was written inline in `GET /dag` and nowhere else, which is how `GET /metrics/{name}` came to return the `bind` block `/dag` had just nulled, and how every data route's 503 came to carry the generated SQL and the absolute tree path C43 had scrubbed from `/health` (grill 2026-10-05 H6). Four things ask it:

- **Definitions.** `_definition_payload(definition, request)` is the only way a `MetricDefinition` leaves `api/` — it nulls `_SENSITIVE_DEFINITION_FIELDS = ("sql", "bind")`. `/dag` and `/metrics/{name}` both call it, and `tests/test_service_surface.py` fails on a `.model_dump()` anywhere in `api/` or `mcp/` that is neither inside it nor named as not-a-definition. `/metrics/{name}/query` refuses (403) on the same predicate.
- **Load errors.** `TreeState.load_error` is a driver's or the parser's own text. `_load_error_text(tree, reveal)` returns it, or `_redacted_error(kind)` — the `load_error_kind` classification in a sentence. `_require_ready`'s 503 (which also swaps the tree path for `<path>`), `_tree_card`'s `load_error`, and `/trees`' `discovery_error` all go through it. `_tree_card(tree, *, reveal_errors)` makes the argument required so a new caller has to decide; the MCP `list_trees` passes `True`, because `/mcp` is behind the token whenever one is set.
- **A failed slice query's cause.** `SliceQueryFailed.public` for everyone, `str(exc)` (with the driver's message) for a caller who may read SQL.
- **Metric names on `/health`.** See that route below.

Why `sql` and `bind`, and why `null`: `/dag` is open by design — the UI is unauthenticated and needs the shape to draw anything — but on a deployment that bothered to configure a token, "the graph is public" should not also mean "our fully-qualified table names and WHERE-clause logic are public". Redacted to `null` rather than dropped, so a client reading `def.sql` sees an absent query rather than a `KeyError`. Unset (the laptop default) behaves exactly as before, and the UI's *show query* panel reads `GET /metrics/{name}/query`, not this route, so it loses nothing.

This is a down payment on hosted mode (roadmap 3.5), not a substitute: one shared secret, no per-user identity, no revocation short of a redeploy.

### State: one `TreeState` per tree (roadmap 2.16)

A process serves **several** trees, and they are peers: a wide tree with revenue at the top, a marketing tree detailing channels and campaigns, a product tree about feature adoption and retention, a tree standing behind a target — any of them durable or disposable, any with a goal or without. So everything that used to sit directly on `app.state` is per-tree and lives on a `TreeState` in `app.state.trees[id]` (`api/trees.py`). Design spec: [`multi_tree_design.md`](../../knowledge/multi_tree_design.md).

| `TreeState` field | Type | Description |
|-----------------|------|-------------|
| `id` / `path` | `str` | The filename stem and the file. The id is never declared in YAML: two files could then claim one, and a filename collision is impossible |
| `meta` | `TreeMeta \| None` | The parsed `tree:` block (title/description/owner/period/goal) |
| `parser` | `Parser \| None` | Parsed metric tree (`None` if its YAML failed to parse) |
| `fetcher` | `BaseDataFetcher \| None` | Fetcher matching the provider type |
| `data` | `GrainedData \| None` | Per-grain frames + `grain_of`/`kind_of`/`last_observed` maps (`last_observed` is captured per metric before the within-grain join; `data_through(m)` converts it to the inclusive last covered date) + `span_of` (each metric's own first and last period; `series(m)` slices to it) + `short_series` (per grain, which metrics fall short of the grain's reach at either edge and by how much) |
| `load_error` / `load_error_kind` | `str \| None` | This tree's parse or load failure, and its stable classification (`parse_error` \| `data_load_error`); gates its data routes only. The raw text reaches only the log and callers `_sees_protected` admits |
| `loaded` / `loading` | `bool` | Drive `state` (`loaded` \| `loading` \| `not_loaded` \| `error`) on the index |
| `traces` | `TraceView` | This tree's view of the shared trace cache, keyed `(name, fit_end)` — the engine's own key |
| `slice_cache` | `BoundedCache` (64) | On-demand sliced frames, keyed `(metric, dimension_source, grain, start, end)` — deliberately separate from `GrainedData` |
| `flow_cache` | `BoundedCache` (64) | Entity-flow transition matrices, keyed by a *pair* of windows |
| `lock` | `asyncio.Lock` | Serializes sampling (analyze + RCA fits) **on this tree** |
| `engine_guard` | `threading.Lock` | Thread-side twin of `lock` (roadmap C41): taken non-blocking by `guarded(tree, fn, …)` inside the worker thread, so a run whose awaiter was cancelled still excludes the next one. Contention raises `EngineBusy` |
| `earliest` / `earliest_task` | `Dict[str, str \| None]` / `Task` | Background history discovery |
| `warm` / `warm_task` | `Dict[str, Any]` / `Task` | Background warm of each metric's default analysis (`BREAKDOWN_WARM=latest`, roadmap 3.10); `warm` is the status `/meta` reports, replaced whole |

App-wide state is what genuinely isn't a tree's: `trees`, `default_tree`, `trace_store`, `warm_gate` (one background warm fit at a time across every tree, and the shutdown flag), `discovery_error`, `auth_error`, and `progress`.

**`api/trees.py` also holds what both doors share.** `mcp/server.py` cannot import `api/main.py` at module scope (`main` imports it, to mount the transport), and for a release that import direction was the reason three policies existed on the HTTP side only. They live beside `TreeState` now, and both surfaces import them:

- **`guarded(tree, fn, *args, **kwargs)`** and **`EngineBusy`** — the C41 guard. Every engine thread starts inside it: `asyncio.to_thread(guarded, tree, fn, …)` in the routes, `_engine(state, fn, …)` in the MCP tools, `_in_daemon_thread(guarded, tree, …)` in the warm. The MCP tools called `asyncio.to_thread(engine_fn, …)` bare (grill 2026-10-05 H7), so the caller most likely to abandon a multi-minute `run_rca` left an orphan that held no guard, and a tool call ran straight through an orphan HTTP was answering 409 for. `test_every_engine_thread_starts_inside_the_guard` enumerates the launches in both files.
- **`refusal_message(exc)`** — the one judgement of what is a refusal (a 422, a `ToolError`) and what is a crash (a 500, `Error executing tool`). `ValueError` and `RuntimeError` (so `SliceNotSupported`, `UnsupportedBinding`), `SliceQueryFailed`, and a failed sampler; `EngineBusy` is deliberately neither. HTTP reaches it through `_unprocessable(e)` — every analysis route says `except Exception as e: raise _unprocessable(e)`, which re-raises a crash unchanged — and MCP through `@_surface_refusals`. Written out per route, the tuple had drifted three ways: `/rca/{name}/slices` kept `except ValueError`, `/analyze/{name}` had no handler at all, and MCP's `_REFUSALS` lacked `RuntimeError` (grill M6, M7).
- **`is_sampling_failure(exc)`** — PyMC's `ParallelSamplingError` derives from `Exception` directly, so a chain dying in a multi-process fit escaped every `except (ValueError, RuntimeError)` (grill L3). Matched by class **name** along the MRO: importing `pymc` to name it would put PyTensor back on the boot path this package defers it off, and a name match survives the class moving modules. The engine catches it at its fit sites; this is the backstop.
- **`SliceQueryFailed(metric, dimension, source, cause)`** — raised by `_run_slice` around the provider fetch, the one place that knows *which dimension* a driver's `BinderException` was about.
- **`WarmGate`** — above.

Four things about this shape are load-bearing:

- **The lock is per-tree.** One global lock is right when there is one tree and one trace cache; with eight it would make an RCA on the revenue tree wait behind a simulation on an unrelated marketing tree, for no reason — the caches they mutate are disjoint. (The `waiting` progress stage stays meaningful: it now means "queued behind another run *on this tree*".)
- **The trace cap is global, and it is a byte budget.** `MAX_CACHED_TRACES = 256` *per tree* would be 256 × N `InferenceData` objects, each holding every posterior draw. One `TraceStore` keyed `(tree_id, metric, fit_end)` is shared, and each tree gets a `TraceView` — a `MutableMapping` speaking the engine's `(metric, fit_end)` key — so `fit_metric` stays a pure function and nothing in `engine/` learns that more than one tree exists. `TraceView.__iter__` snapshots with `list(...)` before filtering, for the same reason `/meta` does (C8): a lazy generator over a dict a worker thread is inserting into raises "dictionary changed size during iteration".

  ⚠️ **An entry count cannot bound memory, because an entry's size scales with the loaded window.** One **NUTS** fit at the engine's defaults (`NUTS_DRAWS` = 500 draws x `NUTS_CHAINS` = 4 chains) of the demo tree's `order_count` over an 830-day window measures **27.0 MB** of posterior — against 13.4 MB for a 1000-draw ADVI fit and 6.7 MB for an ADVI fit at the same 500 — so 256 of them is ~6.9 GB against `demo/fly.toml`'s `memory = "2gb"`. Re-measured 2026-08-24 when NUTS became the default; the 512 MiB budget now holds ~19 such fits rather than ~76 — and tuning the count down just moves the cliff to a wider window. So the real bound is `MAX_CACHED_TRACE_BYTES` (512 MiB, overridable with `BREAKDOWN_MAX_TRACE_BYTES`; `0` disables the byte bound), with the count kept as a secondary backstop against a pathological number of tiny fits. Eviction is insertion-ordered — oldest first — until **both** bounds fit.

  Four details: `_trace_nbytes` sums `nbytes` across the `InferenceData`'s groups, which reads the arrays' own shape/dtype metadata and **touches no data** (the honest alternative, `pickle.dumps`, materializes a second full copy of the very object we are trying not to hold two of); an unknown shape measures 0 and is bounded by the count alone. `__setitem__` calls `_forget` before inserting, since a refit must re-insert at the end *and* drop the old entry's bytes rather than overwriting in place. `_evict` stops at `len > 1`: **the newest entry is never evicted**, because the caller is holding it and about to serve from it, and a single fit larger than the whole budget should degrade to "cache of one", not "cache of none". A non-integer `BREAKDOWN_MAX_TRACE_BYTES` warns and falls back to the default; a negative one clamps to 0.

- **The two per-tree frame caches are bounded too**, by `BoundedCache` — a `dict` subclass whose only added behaviour is evicting the oldest entry on write past `max_entries` (`MAX_CACHED_SLICES` / `MAX_CACHED_FLOWS`, 64 each). Both are keyed by *caller-chosen windows*, so on a public deployment where every visitor picks their own they grew without limit and nothing ever evicted from them. Counts rather than bytes is right here: a cached slice frame is one metric by one dimension over one window — 9,648 rows measured 435 KB, two orders of magnitude under a trace — so 64 of each per tree is a few tens of MB at worst.
- **`progress` is not tree state.** Run ids are already unique, and a poller shouldn't need to know which tree it is watching — which is why `GET /progress/{run_id}` is the one data route with no tree-scoped form.
- **`app.state.<attr>` still reads and writes the *default* tree's.** `BreakdownState` (a `starlette` `State` subclass) aliases every field above onto `app.state`, which is what keeps the MCP server, the README's examples and the whole test suite addressing the same attributes they always have. `app.state.startup_error` is the one composite: `auth_error or discovery_error or default.load_error`.

**Lazy loading (§5.1).** Boot parses **every** tree's YAML (cheap, no I/O beyond the file) and fetches **none**, so `GET /trees` is a complete, instant index without touching a warehouse. A tree's data loads on the first request that needs it, in `_ensure_loaded` — under that tree's lock, off the event loop, with the double check inside the lock so two viewers opening the same cold tree don't both fetch. A tree that failed to load keeps its `load_error` rather than being retried on every request, which would hammer a down warehouse once per click. The exception is a **single-file** `--tree`, which loads eagerly: lazy buys nothing with one tree, and the port being up should mean the data is too (`_eager_trees`; `--eager` asks for the same from a directory).

### Routes

**`GET /health`** — always 200: `{status: "ok", provider, metrics, state, data_through, data_through_bounded_by, short_series, sparse_fills, no_nonzero_data}` or `{status: "degraded", error_kind, error}` (the error being `startup_error`, so an auth misconfiguration surfaces here too). `data_through` is the tree-wide as-of date from `_data_through` — the min of the metrics' `data_through`, the one anchor `/health`, the node cards and `_goal_progress` share — so an external monitor can see a serve whose data stopped advancing (GitHub #117: a production serve was down five days with only `/health` polled, and it said ok). It is `null` before a lazy tree's first load and under `provider: none`, and the route never triggers a load to find out.

  Two things changed with grill 2026-10-05. **H3:** the route promised "never a date invented from the requested window" and published exactly that when a window missed the data — every flow filled with zeros to the requested end, `data_through` that date. `_unobserved(data)` lists the metrics whose loaded series is zero or undefined in every period (one vectorized pass per grain frame; the route is polled), `_data_through` takes no edge from them, and the body names them in `no_nonzero_data`. Such an edge is the window's end — the latest any series can have — so excluding it moves the min only when *no* metric was observed, which is when it must be `null`; the node cards and `_goal_progress` therefore still share the anchor. (`loading.py` refuses an all-empty load outright; this is what the route says for a partly empty one.) **L12:** the fields that name metrics are *the tree*, and under `BREAKDOWN_REQUIRE_AUTH` this was the one place an unauthenticated caller could read them, while `/manifest` strips its card to identity. One policy for the two open routes now: to a caller `_sees_protected` does not admit, `data_through_bounded_by`, `short_series`, `sparse_fills` and `no_nonzero_data` are `null` and `withheld` carries the count of metrics each would have named; `status` and `data_through` are never withheld, so a monitor needs no credential. A degraded body is the same classified body for every caller, token or not. Liveness for orchestrators (the body, not the code, carries degraded-ness) and the UI's first request. Reports on the **default** tree, like every unprefixed route; the per-tree view is `/trees`. One of the three paths that stay open under `BREAKDOWN_REQUIRE_AUTH` — orchestrators cannot present a credential.

**`GET /trees`** — the index's data source: `{default, trees: [{id, title, description, owner, period, goal, provider, metric_count, state, load_error, load_error_kind, progress}], discovery_error}` (`load_error` and `discovery_error` through `_load_error_text` / `_startup_error_text` — this route is open in token-only mode, whatever an earlier comment said) (`period` and `goal` are null on the trees that declare none). Answers from parsed YAML alone and **never triggers a load** — the lazy loading above is worthless if the index pays for it. `progress` is `{current, target, as_of}` for a loaded tree that declares a goal and `null` otherwise — including for the many trees that declare none, which is normal rather than a gap. The pairing with `state` is what keeps it honest: `progress: null` + `not_loaded` means *we haven't looked* and must not render as a zero. `current` is read at the tree's own data edge (the anchor the node cards use, only periods fully completed by it), so the index agrees with what the tree itself shows.

**`POST /trees/{id}/load`** — explicit load behind the index's *Load* button; returns the updated card. A second caller arriving mid-fetch waits on the same lock rather than starting a second one.

**Tree-scoped routes.** Every data route below is registered **twice** from one `APIRouter`: bare, and under `/trees/{tree_id}`. Handlers never see the id — `_tree(request)` reads it off `request.path_params` — so there is exactly one implementation of each endpoint and the aliases cannot drift from the routes they alias. The bare paths mean the default tree, which is what keeps existing deep links, the README's curl examples, the MCP tools and the test suite working unchanged. A path prefix beats `?tree=` or a header: cache-friendly, unambiguous in logs, and a shared URL is self-describing.

`test_project_invariants.py` asserts the mounting itself — every route on the shared `router` reachable at both its bare and its `/trees/{tree_id}` path — by enumerating `router.routes` rather than listing the endpoints, so a route added tomorrow is covered on the day it is added. **Check that kind of property against `app.openapi()`, never by walking `app.routes`.** `app.routes` is not a flat list of routes: since FastAPI **0.137.0**, `include_router` appends one lazy `_IncludedRouter` node per include instead of copying each route into the parent, so a walk counting `.path` there sees two pathless objects where it used to see twenty. That is an upstream representation change and nothing more — routing, the OpenAPI schema and the operation ids are identical across it (measured 0.135.2 → 0.141.1, and independent of the starlette version) — but it reads exactly like an app that lost every data route, and it briefly did.

**`GET /meta`** — `mode` (`"fitted"` | `"cold_start"` — which surface the UI should boot), metrics, data window (null in cold start), provider, per-metric `grains`/`kinds`/`data_through` maps (`data_through` = each metric's honest data edge, which may lag the requested window), `earliest_available` (per-metric earliest provider date from the background discovery task — `{}` until it fills, null per metric when the provider can't say; drives the UI's "history exists before --start-date" nudge), `data_from` (each metric's first covered period — with `data_through`, its own range), `short_series` (per grain, which metrics fall short of the grain's reach and by how much — `{}` when every series agrees; see the loading section above), fitted list (UI bootstrap).

**`GET /dag`** — nodes (`[name, _definition_payload(definition, request)]`) and edges. When `BREAKDOWN_API_TOKEN` is set and the caller presents no valid token, each definition's `sql` and `bind` are replaced with `None` — see the bearer-token gate above.

**`GET /series`** — every metric's series at its native grain: `{metrics: {name: {grain, dates, values}}}` (mixed grains have no shared date axis, so dates are per-metric); hydrates the UI's node cards in a single request (NaN → null).

**`GET /metrics/{name}`** — definition (through `_definition_payload`, so redacted exactly as `/dag`'s), time series, and posterior summary via `summarize_trace` (non-finite values serialized as `null`).

The summary goes through **`_fit_summary(fit)`**, which memoizes it on the `FitResult`'s own `summary_json` field and runs under `asyncio.to_thread`. `az.summary` is the one heavy engine call this route makes and it scales with `draws` — 1.1s on an 830-day ADVI trace at 1000 draws, and the UI's box goes to 5000 — yet nothing memoized it, so it was paid on **every** GET, and `clearRCA` in `app.js` re-fetches every fitted metric after wiping its own cache, issuing N of these back to back. The trace is immutable once fitted, so the answer is too; caching it on the `FitResult` collects it with the fit it describes rather than leaving it to outlive it in a side table. Even memoized it stays off the event loop — it must not be the thing that decides whether `/health` answers.

**`GET /metrics/{name}/query`** — the roadmap-2.11 provenance surface, over `BaseDataFetcher.query_provenance` (see `dbt_provider.py` above). Optional `dimension` selects the sliced query. `sql: null` is a legitimate answer carrying the provider's own `note` (mock synthesizes; the semantic-layer providers never see SQL), and `executed` distinguishes the statement that ran from the one that *would* run for the loaded window — a snapshot hit serves the number without executing anything. 404 for an unknown metric or an undeclared dimension; `_require_ready` 503s a tree that didn't load, since provenance still needs a parsed tree.

**`POST /analyze/{name}`** — `inference_method` (`nuts`|`advi`, default `nuts`), `draws`, `tune`, `chains`, all bounded (50–5000; chains 1–8) and all defaulting to the engine's constants rather than to numbers written here (roadmap C27). Runs `fit_metric` via `asyncio.to_thread` under the lock; stores the trace in `app.state.traces`. A refusal from the fit is a 422 through `_unprocessable` — this route had no handler, so `fit_metric`'s `ValueError` for too little history was a 500 here and a 422 on `/rca`. **`POST /rca/{name}` and `POST /simulate` take the same `inference_method` with the same default**, so the three fitting routes present one vocabulary rather than three; the alternative — a knob on one and a hardcoded sampler on its neighbours — is the meta-defect the four rules exist for.

**Every date parameter is an `IsoDate` / `OptionalIsoDate`**, not a `str`: `Annotated[str, AfterValidator(_iso_date)]`, so FastAPI 422s a malformed date in request validation before the handler body runs. `str` was not a date type and `pd.Timestamp(value)` was not a validator — `pd.Timestamp("")` is `NaT`, which satisfies the annotation, passes every `is None` guard and reaches `snap_window`, where `NaT.normalize()` is an `AttributeError` and a **500** for any client submitting a cleared date field (`banana` raised and correctly 422'd, which is why it went unnoticed). `/analyze` and `/rca/{name}/slices` had run the ISO check inline and their siblings had not; it is one annotated type now, and `tests/test_project_invariants.py` enumerates the routes to check it. Write the `Query(...)` **inside** the `Annotated`, never as the default value — FastAPI rebuilds the field from a default `Query` and silently drops the validator with it. `ScenarioRequest.baseline_start`/`baseline_end` carry the same check as a `field_validator` (the body half), and `grains.to_date(value, label)` refuses `NaT` inside the engine so a non-HTTP caller (the MCP tools) gets a `ValueError` naming the parameter instead of an `AttributeError`.

**`GET /shapley/{name}`** — analysis params required, reference params optional (omit both → engine default; exactly one → 422); thin wrapper over `rca.shapley_attribution`. 422 if no formula or bad windows.

**`POST /rca/{name}`** — analysis params required, reference params optional (same rule). Runs `run_rca` via `asyncio.to_thread` under the lock, passing `app.state.traces` directly — on-demand fits land in the cache with no copying. 404 unknown metric; any refusal (`refusal_message`) → 422, `EngineBusy` → 409. Optional `run_id` opts into progress reporting (below).

**`POST /rca/{name}/slices`** — `dimension` + analysis params required, reference params optional (resolved in `_run_slice` via `resolve_reference_window`, since `slice_attribution` keeps concrete dates — the engine stays pure; result carries `reference_defaulted`). 404 unknown metric; 422 for an undeclared dimension, a provider that raises `SliceNotSupported`, any engine refusal (`RuntimeError` included), or a sliced query the source rejected — `_run_slice` wraps the provider fetch and raises `SliceQueryFailed`, so a mistyped binding `column:` is a 422 naming the metric, the dimension and the driver's error class (with the driver's message for a caller who may read SQL) rather than a bare 500. `_run_slice` (sync, via `asyncio.to_thread` under the lock) computes the fetch span (`min(starts)..max(ends)` — lag-shifted windows are the *caller's* to pass when slicing a lagged parent), reads through `slice_cache` (querying by the same `source`-last-segment rule as startup for SL providers), fetches the `weight` metric's slices too for rates (must share the rate's grain), and calls the pure `slice_attribution`.

⚠️ **`_require_window_loaded(data, span_start, span_end)` runs before any provider call**, raising `ValueError` → 422. Nothing checked these dates beyond "they parse", so a caller could ask for `1900-01-01…2100-12-31` and get a 73,000-day warehouse scan, **held under the tree's lock**, whose frame then sat in the slice cache forever — even though the request went on to 422 for having no data in it. It is checked inside `_run_slice` rather than in the endpoint because the reference window may be *defaulted* there: what matters is the span about to be fetched, not the span that was passed. `_loaded_window(data)` supplies the bound as `(date_start, max data_through)` — `date_start`/`date_end` are period *starts*, so a month-grain tree's `date_end` is the 1st of its last month, and using `data_through` (the same anchor node cards and goal progress use) keeps a legitimate request for the end of the last month from being mistaken for one past the end of the data.

**`POST /simulate`** — `ScenarioRequest` body. Runs `run_scenario` via `asyncio.to_thread` under the lock; `app.state.data` is passed straight through, so a cold-start tree (data `None`) selects the engine's cold-start branch with no route logic. Any refusal → 422. Optional `run_id` opts into progress reporting (below).

**`GET /progress/{run_id}`** — the live stage of an in-flight RCA or simulation. Exists because a minute-long fit behind a spinner is indistinguishable from a hung one, and it needs no job queue: the analysis already runs in `asyncio.to_thread`, so the event loop is free to answer. Three deliberate choices:

- **No lock.** The analysis holds `app.state.lock` for its whole duration, so taking it here would deadlock the report against the thing being reported on. Cheap and unreadiness-checked, but **not ungated**: it is a data route like any other to the bearer middleware, so under `BREAKDOWN_REQUIRE_AUTH` a poller carries the same header the request it is polling for did.
- **Unknown id → `{"stage": null}` with 200**, not 404. To a poller a finished run and a never-started one are the same answer, and neither is an error worth client-side handling.
- **`app.state.progress` is bounded** (`MAX_PROGRESS_ENTRIES`, insertion-ordered eviction) for the same reason as `traces`: a client that navigates away mid-run never sends the request that would clean its entry up, and on the public demo that is every visitor.

`_progress_reporter` registers the id *before* acquiring the lock (stage `waiting`), so a queued run says so. The returned callback is handed to the engine explicitly — `run_rca(..., progress=)` — never read from a global, so `fit_metric` and friends stay pure functions of their arguments and the no-`run_id` path is byte-identical to the old behavior. The callback runs on the worker thread while the poll reads from the event loop, so it **replaces** the dict rather than mutating it: a reader sees the old update or the new one, never a half-written one. `engine/progress.py`'s `report()` swallows callback exceptions — progress must never be able to fail an analysis.

`/series`, `/analyze`, `/shapley`, `/rca`, and `/rca/{name}/slices` guard with `_require_data` (503 degraded, then 422 on a cold-start tree — those analyses consume history that deliberately doesn't exist); everything else guards with `_require_ready` alone.

---

## `mcp/` — MCP server for AI assistants

`mcp/server.py` defines an `MCPServer` ("breakdown") with six async tools — `list_trees` (the `/trees` index, so an assistant asked "why did paid signups stall" can *find* the tree that models paid acquisition before analysing it; a sibling tool rather than a second return shape on `get_tree`), `get_tree` (compact `/meta` + `/dag`; carries `mode`, each metric's declared `dimensions`, and, cold start, asserted baselines instead of a data window), `explain_metric` (definition + neighbors + series summary + fit status; series summary is null on a cold-start tree, with `baseline`/`plausible` declarations in the definition), `run_rca`, `slice_metric` (the traverse-then-slice follow-up: localizes a metric's gap within one declared dimension via the same `_run_slice` path as the endpoint, lag-shifted windows per its docstring), and `run_whatif` (`/simulate`'s engine with `Intervention`/`Assumption` as typed params; `baseline_start`/`baseline_end` are Optional — required on a fitted tree, omitted on a cold-start one). Tools own no state: they read the FastAPI `app.state` (lazy import to avoid the cycle — `api/main.py` imports `server.mcp` to mount it) and run engine calls exactly like the endpoints do, through one helper: `_engine(state, fn, …)` is `async with state.lock: await asyncio.to_thread(guarded, state, fn, …)` — the tree's lock, off the event loop, inside the C41 engine guard. `EngineBusy` becomes a `ToolError` that says nothing was run and to retry. Every tool takes an optional `tree`; `await _state(tree)` resolves it to a `TreeState` (default tree when omitted) and loads it on the way, since the tools are the one caller with no page to show a `loading` state to. `report_url` carries `#tree=`, so a link an assistant hands over keeps naming that tree even if the server's default changes. **Refusals travel on the SDK's *anticipated*-failure channel, and that is a deliberate construction rather than a default.** An MCP tool has two ways to fail and the SDK tells them apart by exception type: `ToolError` means "I saw this coming" and its message is handed to the caller as an `isError` result; anything else is a crash, whose text stays in the server log while the caller gets `Error executing tool <name>`. mcp 2.0.0 forwarded both, so refusals raising `ValueError`/`RuntimeError` worked by accident; **mcp 2.1.0 stopped forwarding crash text** and every refusal here went opaque at once (roadmap C28). So: this module's own guards (`_state`, `_known_metric`, `_require_data`, the dimension check) raise `ToolError` **at the point they decide**, and `@_surface_refusals` — on every tool, enumerated by `tests/test_project_invariants.py` — converts what is raised *deeper*, where the raise site knows nothing about MCP and shouldn't. The set it converts is not a new judgement, and no longer a second copy of one: both surfaces ask `api.trees.refusal_message`, so what HTTP answers 422 a tool returns as a `ToolError` with the same text (`_REFUSALS` remains as the readable statement of the common case — `ValueError`, `RuntimeError`, `SliceNotSupported` — and a test checks each member against the function). A `KeyError` on an engine internal stays a crash on purpose — there is nothing in it for a model to act on, and the SDK logs the traceback for the person who can. `run_rca` guards cold start via `_require_data` — a refusal naming `run_whatif` as the tool that does work.

`mcp/shaping.py` shapes engine results for LLM consumption: `round_floats` (4 significant figures, non-finite → null), `compact_rca` (drops per-contribution `decomposition` **and the node-level `interaction`** — the latter is a readout of the co-movement already inside each contribution's `estimate`, and shipping the summary without the detail that says so invites an agent to add it on top and double-count the co-movement term (roadmap C9); trims `components` to `{estimate, ci_95}` so the trend number keeps its uncertainty, collapses `fit_window` to `fit_periods`, passes `seasonality_warnings` and top-level `reference_defaulted` through, omits null node fields — but keeps a null `ci_95` inside contributions and components: withheld-interval semantics — passes `lag`/`parent_windows` through on lagged contributions, and keeps a degraded node's `status_reason` plus its `baseline`/`actual`/`gap`/`window_aggregate` where they exist), `compact_slice` (window detail → period counts, per-slice nulls and empty caveats trimmed, reconciliation collapsed to status + residual share) with `SLICE_HOW_TO_READ` (excess-vs-contribution, zero-sum excess, `noise_level`, `__other__`, `rollup` as plumbing rather than a caveat, the three-state `localization` verdict — including the instruction never to narrate `long_tail` by naming `__other__` — mix-is-composition, reconciliation, and the lag-shifted-window rule), `compact_scenario` (baseline nodes shrink to `{status, baseline}`, extrapolation stats collapse to the flag; `mode` and any non-null `baseline_ci_95` belief intervals pass through), `RCA_HOW_TO_READ`/`whatif_how_to_read(mode)` (docs/model.md caveats attached to every analysis response; cold-start results append `COLD_START_HOW_TO_READ`, which reframes every number as a stated belief), and `rca_link`/`whatif_link`/`metric_link` (UI deep links matching `applyDeepLink()`'s hash params in `static/app.js`; base URL from `BREAKDOWN_PUBLIC_URL`, default `http://127.0.0.1:$BREAKDOWN_PORT`).

Transport: streamable HTTP mounted at `/mcp`, stateless with plain-JSON responses. Two SDK quirks the wiring handles: a mounted sub-app's lifespan never runs, so the host `lifespan` drives `mcp.session_manager.run()`; and the SDK's session manager is single-use per instance, so the mount is a shim (`_McpMount`) and each lifespan startup rebuilds the transport app (tests open several `TestClient`s per process). The SDK's default Host-header validation admits localhost only; when `BREAKDOWN_HOST` (set by `serve --host`) is non-loopback, `rebuild()` disables DNS-rebinding protection so containers/shared hosts can reach `/mcp`.

`/mcp` and `/mcp/` are one endpoint. Starlette's `Mount("/mcp")` compiles to `^/mcp/(?P<path>.*)$`, so a bare `/mcp` misses the mount and falls through to the router's `redirect_slashes` fallback — a 307 to `/mcp/` — and the SDK's sub-app registers an exact `Route("/")`, so nothing short of the trailing slash reaches the transport. Correct for a browser; a trap behind a bearer token, because curl and several HTTP stacks drop `Authorization` on a redirect by design, so the redirected handshake arrived with no token and failed with a 401 that blamed the token rather than the URL (#116). `_McpTrailingSlash`, a pure-ASGI middleware added last (so outermost), rewrites exactly `<root_path>/mcp` to `/mcp/` in the scope before routing; `/mcphony` and `/mcp/anything` are untouched, the router's redirect stays on for every other route, and `bearer_token` sees `/mcp/` either way. It is a scope rewrite rather than `redirect_slashes=False` on the app because that switch is global: `/trees/` would turn from a 307 into a 404.

---

## Data flow

```
YAML file(s)            (--tree may be a directory: one tree per *.yml, id = filename stem)
  → Parser (Pydantic + NetworkX DAG; nodes carry MetricDefinition incl. grain/kind)
    → lifespan: parse every tree, load none  →  app.state.trees[id] (TreeState)
    → load_tree(tree), on first use: fetch_metric(name, window, grain, kind) per metric
        → build_grained() → app.state.data (GrainedData: per-grain frames)
        → POST /analyze/{name} → fit_metric() at the node's grain → FitResult → app.state.traces
        → POST /rca/{name}     → run_rca(dag, data, app.state.traces, ...)
                                   ├─ fits missing probabilistic nodes (NUTS by default, node grain)
                                   ├─ snaps windows per node; three-game Shapley (formula)
                                   │  / beta_raw posterior (probabilistic)
                                   └─ {"nodes" (status/grain/effective_windows/...), "ranked_causes", ...}
        → GET /shapley/{name}  → shapley_attribution() → {"gap", "attribution", "decomposition", ...}
        → POST /rca/{name}/slices → _run_slice(): fetch_metric_sliced (slice_cache read-through)
                                   → slice_attribution() → {"slices" (excess-ranked), "reconciliation", ...}
        → GET /metrics/{name}  → summarize_trace(best cached fit for name)
```
