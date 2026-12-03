# Roadmap log — the long-form history the table used to inline

Every row of [`roadmap.md`](roadmap.md) whose body had grown into an essay
(the 2026-08-29 grill measured 31,000 words, 39 lines over 2,000 characters,
one of 9,321) keeps its full text here, verbatim and frozen at the compression
date, one section per ID. **The roadmap table remains the source of truth for
status**; this file is the archive of the reasoning, measurements and
corrections each row accumulated while it was being worked. Statistical
measurements are canonical in the
[statistics white paper](statistics_whitepaper.md) — where a figure here
disagrees with the paper, the paper wins.

New convention (same grill): a roadmap row carries its ID, status, one-
sentence statement and a link. When closing a row grows more than a sentence
or two of account, the account goes in this file under the row's ID.


## C1

**Status at compression:** ✅

**tz-aware dates must fail loudly, not silently zero** — `pd.to_datetime` on a `TIMESTAMP` column preserves tzinfo; `floor_period` calls `.normalize()`, which preserves it too, so the alignment guard at `data_fetch.py:414` passes. The tz-aware index then matches nothing in the tz-naive `period_spine`, `notna().any()` is False so the trailing trim is skipped, and `fillna(0.0)` returns a **full spine of zeros**. Coerce to tz-naive (warning when tz was present) and raise when the spine join drops every row. Shipped as two shared module-level helpers in `data_fetch.py`: `_to_naive_dates` (drops the zone, keeping the labelled wall-clock date — converting through UTC would move a `+09:00` midnight back a day) runs before anything else touches the dates, and rows that *all* miss the spine now raise instead of zero-filling, since a query ignoring its bound window is a bug rather than an all-quiet series

**Why:** **Ship first.** Any SQL returning `TIMESTAMP` rather than `DATE` (Databricks attaches UTC) turns a whole metric into zeros. `_check_contiguous` passes because the spine is complete, nothing logs, RCA reports a −100% gap and confidently attributes it — and then `snapshots.py` writes the zeros to parquet and serves them forever. A transient connector setting becomes committed data


## C2

**Status at compression:** ✅

**Snap `cloud` and `local` to the period spine** — `CloudDataFetcher.fetch_metric` (`data_fetch.py:176`) and `LocalDataFetcher.fetch_metric` (`:261`) floor the labels and return; only `warehouse` and `mock` call `period_spine` and drop partial edge periods. Lift the warehouse fetcher's spine/trim/kind-fill block into a shared `BaseDataFetcher` helper and call it from all three. Same change: **warn** on interior gap-fill instead of silently zeroing a flow. Shipped: `_align_to_spine` holds the spine/trim/kind-fill contract and all three providers call it, so partial edge periods are dropped everywhere and interior gap-fills log the periods they invented. Label policy stays per-provider by design — warehouse errors on a misaligned label (the SQL author owns the aggregation), the semantic-layer providers floor with a warning (dbt may use non-Monday weeks)

**Why:** A window ending Tuesday on a `grain: week` metric returns a two-day partial week as a full row at ~2/7 normal volume, and `snap_window` treats it as whole — a manufactured −71% gap. `/meta`'s `data_through` then reports coverage through days that were never fetched. A three-day ETL outage becomes three zero days, indistinguishable from a real collapse. The mock provider snaps correctly, which is exactly why the test suite never sees this


## C3

**Status at compression:** ✅

**Publish the exact Shapley value as `estimate`** — `rca.py:553` reports `float(phi_b.mean())`, the bootstrap mean of a *nonlinear* function of jointly-resampled window means, while `unexplained` (`:586`) comes from the separate **exact** call. `shapley_attribution` already returns exact per-parent values in `result["attribution"]`; use them, and keep the bootstrap for the interval only. Flip `test_rca_formula_attribution` from its 5% tolerance to exact and re-pin the golden. Shipped: `estimate` is now `sh["attribution"][p]` and the two-level `decomposition` parts are exact too, so the split sums to the estimate as exact values rather than in expectation over replicates; the bootstrap supplies `ci_95` and `prob_same_direction` only. The golden test was re-pinned (`gap` and `unexplained` unchanged — they always came from the exact call) and now also asserts the reconciliation property, which is what let the bug survive a golden test in the first place. Residual on the pinned tree: 3.78 → 4.5e-13

**Why:** Joint resampling induces `Cov(x̄,ȳ) ≠ 0` and the means-bridge is bilinear, so `E[φ_boot] ≠ φ_exact` — contributions don't reconcile with `gap`, contrary to [`docs/model.md`](../docs/model.md). The golden test encodes the discrepancy today (`gap − unexplained` off by 3.78). We compute both numbers and publish the wrong one; on a ratio with a noisy denominator the bias is unbounded in principle


## C4

**Status at compression:** ✅

**Bootstrap degeneracy guard and short-window attenuation** — two parts. (a) `single_period` (`rca.py:465`) keys on `n_periods == 1`, so a window in which a parent is *constant* (unlaunched feature, zero-inflated series) collapses every replicate to the same value and ships a **zero-width `ci_95` with `ci_status: "ok"`**; key the guard on the resampled spread instead. (b) `_block_bootstrap_indices` (`:188`) caps the block at `n // 2`, which lands on the midpoint of the degeneracy curve it is reasoning about — the resampled variance of the window mean is attenuated, worst on short windows, and non-monotone in `n`. *Data-driven block length stays [S6](#statistical-rigor-s--a-standing-workstream)*. **Confirmed in production (2026-08-11)** by the Northern Nights deployment, which promotes (a) from a hypothetical to a measured failure: a festival's `flip_comms` intensity node is identically zero across the whole reference window, and the shipped attribution reported `ci_95 = [0.00, 24.94]` — a lower bound sitting exactly on zero — with `ci_status: "ok"`, on the parent the analysis then ranked **first** at ~89% of the gap. Seasonal businesses hold a parent at zero for months at a time, so this is their default state rather than an edge case. **Shipped 2026-08-13**, both parts. *(a)* Two tests rather than one, because keying the status on the published width alone flags every additive identity in every tree — a linear formula's co-movement term is exactly zero for every replicate by construction. So: a **cause** test on the resampled inputs (`max − min ≤ 1e-9 × level`, relative to the parent's own level so a metric in millions and a rate behave alike) sets `ci_status: "degenerate_bootstrap_spread"`, and an independent **effect** test withholds any `ci_95` whose width is ≤ 1e-9 of the node's level, taking `prob_same_direction` with it — identical replicates otherwise report 1.0, a confidence read off no information. Both paths, formula and posterior. Settled as one invariant while there: **no published `ci_95` is ever zero-width**, which also removed a structurally-absent `components.seasonal` reporting `{estimate: 0.0, ci_95: [0.0, 0.0]}` — a zero-width interval about a term the model never had. *(b)* The cap is `n // 4`, chosen from measurement, not from taste: the old `n // 2` gave a resampled-to-true variance ratio of **0.46–0.63 for every n ≤ 16** and was non-monotone (0.55 at n=13, 0.50 at n=14); `n // 4` gives 0.74–0.90 across all n with a non-decreasing block rule, and is on or within 0.03 of the optimum on an AR(1) at ρ=0.6. The old cap was not a trade-off — it sat on the wrong side of the peak for dependent data *and* halved the variance for iid

**Why:** Formula-node CIs come **entirely** from this path with no offsetting term, and [`docs/model.md`](../docs/model.md) sells the bootstrap as the honesty mechanism for exactly the short "what happened this weekend?" windows where the attenuation is worst. A too-narrow interval on the engine's most-quoted number violates principle 3 twice over


## C5

**Status at compression:** ✅

**`ranked_causes` inverts on near-zero gaps** — `rca.py:751` uses `min(abs(share), 1.0)`, and `share_of_gap` is `None` only when `abs(gap) < 1e-12` (absolute, not relative to node scale). A node with `gap = 1e-6` and two parents at `+0.5` / `−0.5` yields shares of ±5×10⁵, both clamped to **1.0**. Make the guard relative to node scale and penalize `\|share\| ≫ 1` rather than saturating at it. **Amended 2026-08-12 — the near-zero framing above is too narrow, and the row understated its own reach.** Regenerating the README's MCP transcript surfaced a second trigger with nothing pathological about it: on the **bundled demo tree**, over an ordinary two-week window, `ranked_causes[0]` is `order_count` with a score of exactly **1.0** — clamped from a true share of **1.653**. The gap is not near zero (+$596/day on $26.4K); the share exceeds 1 simply because two parents pull in opposite directions, which is the common case the unclamped `share_of_gap` design exists to express. So the defect is not an edge case reachable with a contrived tree: it fires on the first tree a new user opens, on the number the UI shows most prominently, and it reads as certainty (`1.0`) exactly when the split is *least* settled. Fixing this should treat "share exceeds the gap" as the primary case and near-zero gaps as the degenerate tail of it, not the other way round. **Shipped 2026-08-13.** The guard is now relative to node scale (`\|gap\| ≤ 1e-12 × max(\|baseline\|, \|actual\|)`), and the same absolute-epsilon mistake was found and fixed in two more places in the file, `relative_change` among them — it was a habit, not a slip. The weight is `min(\|s_p\|, 1) / max(1, Σ_q \|s_q\|)`: the denominator is the node's **cancellation factor**, how much gross parent movement the decomposition needed in order to net out to the gap. A share far past 100% now means the split is *less* well-identified, which is what it always meant. Three consequences worth recording: a single-parent node collapses to exactly `min(s, 1/s)`, so 165% scores 0.61 and ranks below a clean 80%; a node's parents' weights sum to ≤ 1, so **a hop can no longer inflate influence** (each parent could previously take the child's full score); and the accumulation tie the row below predicted is broken the right way — noisy ≈ 5e-4 against a clean explainer's 0.5. On the bundled demo the leader is unchanged but honest: `order_count` 1.0-by-saturation → **0.4406**. Same change drops ranked rows no hop ever reached (`via` is never `null` now), since a metric with no attributive path is not a triage candidate and every consumer was inventing that filter independently

**Why:** The metric that most conclusively did *not* move hands its full influence score to everything above it, and scores accumulate across children — so a well-connected node with several quiet children can top the ranking on pure offsetting noise. `ranked_causes` is the most prominent number in the UI. "Documented as a heuristic" does not cover "inverted on a specific, common input"


## C6

**Status at compression:** ✅

**Reject duplicate metric names** — `parser.py:479` adds nodes then edges in two passes with no uniqueness check, and `MetricTreeConfig` (`:466`) has no validator. The second definition wins `nodes[name]["definition"]` while **both** metrics' edges are added. **Shipped 2026-08-13** — and it was one validator, firing before `_build_dag` so a merged node cannot exist even transiently, naming every duplicate with its position in `metrics:` and each definition's `source` as a fingerprint. **Three more silent name collisions came out of asking what else collides the same way**, which is the part worth recording: *(i)* **duplicate YAML mapping keys** — PyYAML keeps the last, so a repeated `priors:` or `dimensions:` entry was discarded with no error anywhere; fixed at the loader, so every mapping in every tree is covered at once, and it catches the YAML 1.1 trap from the other direction too (`on:` and `true:` are one key). *(ii)* **`parents: [a, b, a]`** — silent, and the sharpest: `defn.parents` ends up longer than `predecessors`, and the UI reads `beta_raw[i]` positionally off `defn.parents`, so every coefficient after the repeat was *displayed against the wrong parent*. The load-bearing invariant failing in the one surface a user reads. *(iii)* **duplicate seasonality names** — not silent but opaque, dying at fit time with PyMC's `Variable name sin_weekly_h1 already exists`, an error that never mentions the tree. A metric listing *itself* as a parent was already refused by the cycle check, and dimension-name shape was already validated. Same change adds the parse-time half of 2.18's Shapley parent cap, so an author learns at tree load or from `breakdown doctor` rather than five minutes into an RCA

**Why:** `list(dag.predecessors(name))` is the axis order of `beta_raw` — the load-bearing invariant AGENTS.md names. With a duplicate, `predecessors` returns the union while `priors`, `lags` and `expected_signs` are validated against the winning `defn.parents`, so every declared prior lands on the wrong axis or silently falls back to `Normal(0,1)`, and `_fetch_all_metrics` overwrites the data too. Nothing raises. One validator fixes it


## C7

**Status at compression:** ✅

**Bound cold-start baseline draws** — `engine/simulate.py` computed `sigma = (high − low)/(2·z90)` and called `rng.normal(mu, sigma, n_draws)` unconditionally; declared `plausible` bounds were loaded but consulted only *post hoc* for extrapolation flags, never at sampling time. Truncate at `plausible` min/max, add a **LogNormal** baseline option (`LogNormal` already exists for edge priors), and stop reporting the Monte-Carlo **mean** as the central number on ratio nodes. **Shipped 2026-08-17, as option 1 of the decision the milestone report framed** — with one deliberate deviation from this row's third clause, recorded because the row said the opposite. *(a)* `_baseline_draws` truncates to `plausible` bounds by **rejection resampling, not clipping** — clipping piles a point mass on the bound, turning "customers cannot be negative" into "there is a 1% chance of exactly zero customers", a belief the author never stated; a `baseline` whose mass lies almost entirely outside its own `plausible` range is a contradiction and raises with both declarations named, since only the author knows which is wrong. *(b)* `baseline: {distribution: LogNormal}` reads `[low, high]` as the central 90% interval on the log scale (`low > 0` required — no support at zero), spelled like the edge priors' distributions. *(c)* the central number **stays the Monte-Carlo mean, made to exist** rather than being replaced: a formula dividing by a belief whose draws cross zero is refused at simulate time, naming the divisor and the remedies (a `plausible` floor, a LogNormal, a tighter belief) — `divisor_expressions` walks the formula AST, counting a constant negative exponent as a division in costume. A median centre was considered and rejected: the mean's linearity is what keeps per-source Shapley contributions summing exactly to `delta.estimate`, and trading that away on the least-evidential surface would spend the additivity brand to avoid a refusal. The bundled `cold_start_tree.yml` needed nothing — every belief already declares `plausible: {min: 0}` and its only formula multiplies

**Why:** On the shipped `cold_start_tree.yml`, `paying_customers` draws ~1% **negative customer counts** and `mrr` inherits them. On ratio formula nodes `base_mu[n] = base_draws[n].mean()` takes the mean of a Cauchy-like ratio, which does not exist: a founder saying "somewhere between 2 and 40 signups a month" — an ordinary order-of-magnitude belief — gets a **$2.1M CAC** with a negative lower bound. Cold start is a demo mode now, and a demo that prints a negative customer count is worse than no demo


## C8

**Status at compression:** ✅

**Trace cache, concurrency, and the NaN 500** — `app.state.traces` has no eviction, no TTL and no size bound, and its key `(name, fit_end)` (`api/main.py:504`) ignores inference method and `draws`, so `POST /analyze/{name}?draws=50` poisons the key `run_rca` later reuses. `/meta` (`:393`) and `_pick_fit` (`:155`) iterate the dict outside `app.state.lock` while `run_rca` mutates it from a worker thread. `slices.py:326` writes `np.nan` into `share_b` on near-zero reference totals, which reaches `np.percentile` (`:268`) and then Starlette's `allow_nan=False` as an unhandled **500** Shipped: all four parts. `/meta` and `_pick_fit` snapshot the dict with `list(...)` before iterating (the regression test pins the switch interval at 1e-6 to make the race near-certain — ~95% of iterations against the pre-fix code, 0% after); `_remember_fit` bounds the cache at `MAX_CACHED_TRACES = 256` with insertion-ordered eviction and refuses to let a *worse* fit displace a better one (NUTS over ADVI, then draw count), which keeps the deliberate confirm-with-NUTS upgrade working while blocking the accidental 50-draw downgrade; and `_excess_fields` drops non-finite replicates before `np.percentile`, withholding the interval when too few survive rather than emitting a NaN the encoder turns into a 500

**Why:** The reference tree has 107 metrics; one RCA adds ~100 `InferenceData` objects and a second `analysis_start` adds 100 more — the user OOMs their own process. The poisoned key falsifies `shaping.py:133`'s promise that the deep link reproduces the numbers. The unlocked iteration raises `dictionary changed size during iteration` precisely while the UI polls a long RCA. *(The wider auth surface is deliberately **not** here — the default bind is loopback and `BREAKDOWN_API_TOKEN` gates `/mcp`; that belongs to [3.5](#horizon-3--make-it-findable-and-sticky-it-comes-to-you).)*


## C9

**Status at compression:** ✅

**The agent payload double-counts the interaction** — `compact_rca` (`mcp/shaping.py:257-262`) drops each contribution's `decomposition` but **keeps** the node-level `interaction`. Contribution `estimate` is already `means + comovement` (`rca.py:549`) and `interaction` is the sum of exactly those comovement parts. Drop or relabel it. Same item: `components` is collapsed to `{k: v["estimate"]}`, so the trend number reaches the narrator with no uncertainty at all, and `WHATIF_HOW_TO_READ` (`shaping.py:110`) says contributions sum to the delta *estimate* when they sum to the *point* delta. **Sharpened 2026-08-17:** `interaction` appears in `shaping.py` exactly once — the line that emits it. It is **never mentioned in `RCA_HOW_TO_READ`**, so the payload whose differentiator is that caveats travel with it ships an undocumented field that invites exactly the double count; the fix is a `how_to_read` sentence as well as a schema change. Budget the README MCP-transcript regeneration — the payload shape is pinned by `tests/test_docs_examples.py`. **Shipped 2026-08-17:** `compact_rca` now **drops** `interaction` rather than relabelling it — the compaction already drops the per-contribution `decomposition` that explains it, and a summary of a dropped detail, shipped without the detail, reads as one more term to add; the full HTTP payload keeps both halves together, so nothing is lost, only the invitation to double-count. Zero how_to_read prose spent (the guides have a hard 3200-char budget in `test_mcp_shaping.py`; field absence needs no caveat), and a test now pins `interaction` out of the compacted node so it cannot silently return. `components` keep `{estimate, ci_95}` per component, withheld intervals staying null; `WHATIF_HOW_TO_READ` now says contributions sum to `delta.estimate`, not the posterior. One expected trap that didn't fire: the README's MCP transcript needs no regeneration — it quotes only HTTP-payload figures (estimates, CIs, `unexplained`, `ranked_causes`), all untouched, and `test_docs_examples.py` passes unchanged. One stale doc found in the sweep: `docs/ai-context/python-backend.md` still carried the ⚠️ claiming `compact_rca` shrinks failed nodes to `{status, grain}`, fixed long since — removed

**Why:** An LLM narrating "parents contributed X and Y, plus an interaction of Z" double-counts the entire co-movement term. The MCP surface is the strategic asset — `how_to_read` caveats travelling with the payload is the idea nobody else has — and a payload that invites arithmetic error undoes it. Cheap to fix, and the failure is invisible in review because the tree used to demo it is multilinear


## C10

**Status at compression:** ✅

**Bring `b2b_mrr_tree.yml` up to the schema it is the reference for** — audited: 107 metrics, 47 formula nodes, **6 probabilistic**, 114 edges of which 100 are deterministic; and **zero** `grain`, `kind`, `dimensions`, `expected_signs`. All 31 rate-shaped metrics inherit `grain: day, kind: flow`, violating the guidance the README sets in bold; `total_mrr` and `total_customers` are described as stocks and declared as flows; `total_email_subscribers` is defined as the period's *net add* and then multiplied by send frequency. Add `grain`/`kind` throughout, `dimensions` on sliceable nodes, `expected_signs` on the 14 learned edges, fix the net-add definition and the `product_qualified_leads` collinearity. Consider a parse-time lint for rate-shaped names inheriting `kind: flow`. Shipped: the tree is now 106 metrics / 112 edges, cut **day + month** (acquisition funnel daily, MRR waterfall and enterprise close monthly) with three documented day→month handoffs; `kind` declared on every node — **46** rates, not the audited 31, because the audit's name heuristic missed the 8 `average_*` nodes, the 6 durations and the 2 per-unit intensities, all of which are equally non-aggregatable; 6 stocks; `dimensions` on 26 nodes (55 declarations) over region / plan_tier / segment / channel, with `weight` wired on every rate; `expected_signs` on all 12 learned edges. The PQL collinearity was fixed rather than annotated (rates on rates); `opened_new_business_opportunities` became a formula over a named `sql_to_opportunity_rate`, removing the last level-on-level edge; `total_email_subscribers` became a leaf stock and its two net-add parents were dropped. Weeks are impossible here, not merely unused — every branch converges on `total_mrr` and weeks do not nest in months. Also shipped: the parse-time lint (a **warning**, and only when `kind` was left at its default, so `kind: flow` written explicitly is the escape hatch), `tests/test_reference_tree.py` (nothing loaded this file before, which is how it drifted), and `kind: rate` on the bundled jaffle example's `average_order_value`, which the new lint caught immediately

**Why:** It is cited as the worked reference tree, so it is the answer to "how hard is this to author" and the shape a new author copies. Today it would mis-model 31 rates, mis-aggregate 3 stocks, carry a definitional error and a structural collinearity, and — with zero `dimensions` — cannot run the slicing workflow at all. Largest item here, and the one most likely to surface further engine gaps while doing it


## C11

**Status at compression:** ✅

**The mock provider ignores the schema it is generating for** — `MockDataFetcher._tree_data` (`data_fetch.py:648`) draws every root from `rng.uniform(50, 5000)` regardless of `kind`, so a `kind: rate` leaf is generated on the same scale as an impression count. In a funnel of `count × rate` identities the error compounds once per level: on the reference tree `total_mrr` means **1.5×10²⁵**, and every node with `format: percent` renders a five-digit percentage. Same function, second defect: probabilistic nodes use `coefficient`'s `mu` for *all* parents, falling back to `rng.uniform(0.1, 0.5)` — per-parent `priors` are never read and no coefficient is ever negative, so a correctly declared `expected_signs: negative` edge produces a **guaranteed spurious `sign_warnings`**. Generate rates in (0,1), durations/intensities on a small positive scale, and read per-parent priors. Shipped: leaf generation is kind-aware (`_mock_rate_scale` — a share in (0,1), or a per-unit magnitude for a duration/average/`_per_` name, both clipped to their band and given a damped walk, since an undamped one drifts a share negative over a long window); learned edges read the **per-parent** prior with a distribution-aware representative value (`_mock_coef`: `Normal` → `mu`, so a declared negative really is negative; `HalfNormal` → `E[·]`); and a probabilistic **rate** child now takes parent *deviations* around its own level rather than `sum(coef × parent)`, which had put a conversion rate on its regressors' scale — the composite is rescaled by a positive scalar, so every parent keeps its sign and its share of the signal. Flows and stocks are untouched, so all-flow trees stay byte-identical (the pre-grain golden still passes unchanged). On the reference tree `total_mrr` went from **1.5×10²⁵ to ~$3.2M**, ARR to ~$38M, every rate landed inside its band, and the 3 spurious `sign_warnings` went to **0**

**Why:** The mock is the demo, the tutorial, and most of the test suite. C7 already established the standard — "a demo that prints a negative customer count is worse than no demo" — and this prints a $10²⁵ MRR. Worse, the sign defect makes the engine's own honesty diagnostic cry wolf on exactly the trees that use it correctly, training authors to ignore it


## C13

**Status at compression:** ✅

**The mock generates every leaf independently, so a difference identity goes negative** — `MockDataFetcher._tree_data` (`data_fetch.py:1088-1180`): `controllable_attrition = cancel_requests − saved_cancel_requests` on the reference tree draws both leaves as independent random walks with nothing holding `saved ≤ requests`. **Measured 2026-08-13 over 2024-01-01 → 2024-12-31, and the row was wrong on two counts.** It is not that the difference *can* go negative: `controllable_attrition` runs −3,043.0 to −2,471.7 and is negative in **100% of periods**, because `saved_cancel_requests` (3,357.4–4,214.8) exceeds `cancel_requests` (924.8–1,220.2) in every one — the mock puts the two leaves on unrelated scales, so the node never once holds a possible value. And `churned_customers`/`churned_mrr` do **not** inherit it: `churned_customers = controllable_attrition + uncontrollable_attrition` stays positive (1,467.8–2,413.6) because the uncontrollable term is larger. Blast radius is one node, not three, and there is no churn that adds MRR. Both corrections came from running the tree and reading the series, which is the [`read-the-numbers`](../.claude/skills/read-the-numbers/SKILL.md) practice doing exactly what it is for. The generator walks the DAG in topological order and could constrain the leaves of a subtraction (generate the subtrahend as a share of the minuend), or fall back to non-negative clipping on `flow` nodes whose formula is a difference. **The 2026-08-17 audit settles the choice**: clipping is ~5 lines but produces a worse demo — with the leaves on unrelated scales (3,357–4,215 vs 925–1,220) the clip yields a series identically 0 in 100% of periods, which then trips C4's `degenerate_bootstrap_spread` guard and renders as a withheld interval on a node that should just be a normal number. Subtrahend-as-share-of-minuend is the fix; budget the golden re-pin, since all-flow trees are byte-identical today. **Shipped 2026-08-17**, as the constraint rather than the clip — clipping is ~5 lines, but with the leaves on unrelated scales it yields a series identically 0 in 100% of periods, which trips C4's `degenerate_bootstrap_spread` guard and renders a withheld interval on a node that should just be a normal number. `MockDataFetcher._difference_constraints` maps subtrahend-leaf → minuend-leaf for every formula that is a plain `Name - Name` over two same-grain flow leaves, and the generator draws the subtrahend as a damped-walk share of the minuend clipped to (0.1, 0.9) — so `saved ≤ requests` holds *per period*, the subtrahend inherits the minuend's level and seasonality, and the share still varies (it is not a constant fraction a fit would see as collinear). Deliberately out of scope, documented in the method: multi-term differences (`a + b - c`), a formula or learned node on either side, rate-kind leaves (already banded), and mixed-grain pairs. Measured post-fix over the same window: `controllable_attrition` **311.2–433.3, negative in 0% of periods** (was −3,043.0 to −2,471.7, 100%); `cancel_requests` byte-identical at 924.8–1,220.2; `saved_cancel_requests` 601.1–793.2 (share of requests 0.644–0.668, σ=0.0068); `churned_customers` 4,565.5–5,695.8, still positive. Difference-free trees are byte-identical by construction — the pre-grain golden (`test_mock_all_day_tree_pinned_values`) did not move — and the property is pinned on both a minimal tree (`tests/test_data_fetch.py`) and the reference tree itself (`tests/test_reference_tree.py`) Distinct from [C11](#horizon-0--correctness-numbers-the-engine-cant-defend), which was about *scale*; this is about *sign*, and it survives C11

**Why:** Smaller blast radius than C11 — 3 nodes on the reference tree, bounded magnitudes, no compounding — but the same class of defect: the demo shows a number the business it is modelling cannot produce, and a reader cannot tell the fixture's limitation from an engine bug. Cheap to fix once someone decides which of the two strategies is less surprising


## C12

**Status at compression:** ✅

**A rate's slicing `weight` must share its grain, but nothing checks until slice time** — `_run_slice` (`api/main.py:1731-1739`) raises when `weight_defn.grain != defn.grain`, which is the first moment anyone finds out. `Parser._validate_dimension_weights` (`parser.py:1600-1611`) already walks the DAG with both definitions in hand and already validates that the weight names a real metric; the grain agreement belongs in the same loop. **Sharpened 2026-08-17, two ways.** *(i)* "500s" below is stale — the endpoint now catches `ValueError` → **422**; the substance (a runtime failure on a tree that parsed, booted and RCA'd clean) holds. *(ii)* It is not just a late check but a **policy contradiction between two files**: `_validate_denominators` (`parser.py:1485-1498`) accepts a denominator at a *finer, nesting* grain, and `dimensions[].weight` defaults *from* `denominator` — so a month-grain rate over a day-grain denominator parses clean, computes its window aggregate correctly through `weights_for`'s resampling, and then 422s on the first slice click against `_run_slice`'s *strict equality*. Moving the check to the parser forces the policy decision first: strict equality (simplest; newly rejects trees that parse today — a breaking schema change under the pre-1.0 contract) or accept-finer-and-resample in `_run_slice` (consistent with `weights_for`, breaks nothing, ~40–60 lines). No shipped tree currently has a mismatch, so either lands safely now. **Shipped 2026-08-17.** Strict equality at parse time, scoped to where slice time is reachable: the check lives in `_validate_dimension_weights`, one method above `_validate_grains`'s cross-node work, and fires only when the rate declares `dimensions` — a finer-nesting denominator stays legal on a rate that only aggregates (the window aggregate resamples; the sliced blend does not), and becomes a parse error the moment slicing becomes reachable. The `_run_slice` raise stays as a backstop for callers who assemble a DAG without the parser

**Why:** A tree parses clean, boots clean, serves `/meta` and the whole tree RCA clean, and then fails the first time a user clicks a rate node's **slice by** row. Authoring the reference tree hit this and had to route around it by hand — the check exists, it is just three seconds too late to be useful


## C14

**Status at compression:** ✅

**The deployed demo served 503 to every first visitor** — three compounding causes, found by timing the public instance. (a) `engine.model` imported `pymc`/`arviz`/`pytensor` at module scope and sits on `api.main`'s import path; they are ~80% of the process's import cost, and uvicorn cannot bind until module import finishes, so the container took **43s** to serve its first byte (the VM itself was up in 1.0s) while Fly's proxy gave up at ~46s. (b) `demo/Dockerfile` ran the server through `uv run --no-sync`, whose project discovery costs ~0.5s on a *warm* cache and every container start is cold. (c) the UI made a single `/health` request and rendered nothing if it failed, so the failure mode was a blank page rather than a message. Shipped: the three imports moved into the five functions that use them (`_PRIOR_DISTRIBUTIONS` became a frozenset of names resolved with `getattr`), `lifespan` warms them on a daemon thread *after* the data load so the cost does not simply move onto the first *Run analysis* click, `CMD` calls the console script directly, and `apiWithWake()` retries 502/503/504 and dropped connections with backoff behind a "Waking the server up…" status and a **Try again** banner. `import breakdown.api.main` 2.50s → 0.97s; local launch-to-serving 2.48s. Three tests pin it, because one convenient top-level `import pymc` silently undoes the whole thing

**Why:** The demo URL ships in the v0.1.0 release notes and the PyPI sidebar — the two places a stranger's first click lands — so this was the product's first impression failing closed. **The 503s are not fixed by this alone:** the Fly account is on a trial that force-stops machines after **5 minutes** of runtime regardless of traffic or config, which no `fly.toml` setting overrides and which also discards the pre-warmed trace cache `demo/prewarm.py` exists to fill. Separately, `min_machines_running = 1` has never reached production: the `Deploy demo` workflow has failed **6/6** on a missing `FLY_API_TOKEN` (no repo or `demo`-environment secret exists), so the live machine still runs the Aug 4 config. Both are account/CI actions, not code


## C15

**Status at compression:** ✅

**A dbt metric's `filter` is silently dropped — the node serves the unfiltered measure** — `dbt_manifest.py:130`. `Metric`/`MetricInput` don't model MetricFlow's `filter` (nor `fill_nulls_with` / `join_to_timespine`), `_Node` sets `extra: "ignore"`, and `_translate_simple` never checks for one, so a filtered dbt metric translates into a filterless `BindingSpec`, is **not** reported in `BridgeResult.skipped`, and the generated SQL aggregates the entire relation. Broader than metric-level `filter`: MSI models `join_to_timespine` and `fill_nulls_with` on `PydanticMetricInputMeasure` and `filter` on `PydanticMetricInput`, so a **ratio** whose numerator or denominator carries a filter, and any measure declaring `fill_nulls_with: 0`, mistranslate the same way — fix the whole set of semantics-changing input fields, not just the one. **Fix now:** skip any metric whose own filter, or whose input's filter/fill/timespine flags, are truthy, with a reason naming the construct, exactly like the existing `non_additive_dimension` skip — `BindingSpec` has no filter field at all, so refusing is the only correct behaviour available today. Real filter support (`where:` on `BindingSpec`, fed by dbt's `where_sql_template`) is ~80% of real trees and is a follow-on item, not a patch — filed as [2.17](#horizon-2--make-it-repeatable-a-stranger-can-onboard). **Shipped:** `WhereFilter`/`WhereFilterIntersection` normalise all four serialisations MetricFlow has accepted (a shape we didn't recognise would have parsed as *no filter* — the same defect again), `MetricInput` splits into metric-ref and measure-input shapes, and one `_unsupported_semantics` guard runs before dispatch so simple, ratio and derived are covered together. Two traps the fix had to avoid, both pinned by tests: `fill_nulls_with: 0` is **falsy**, so a truthiness check would let through the commonest value (the test is `is not None`); and an empty filter intersection is a **truthy** Pydantic model, so refusal keys on a non-empty predicate rather than on the object. dbt writes these in four places depending on spec version and whether the manifest went through its flattening transform — checking one is how this survived

**Why:** **Inverts the product's core promise.** The pitch is that breakdown computes over the semantic layer the client already governs; serving a different number *under the governed metric's name* is the one failure that cannot be argued down as a modelling caveat. `filter` is the single most common way a real dbt metric narrows a measure, and nothing catches it: the bridge succeeds, `skipped` is empty, and `doctor` passes because the grain assertion still sees one row per grain key. The tree is then fitted and attributed against a number several times larger than the governed metric


## C16

**Status at compression:** ✅

**Editing a metric's `sql:`/`bind:` doesn't invalidate its snapshot — and provenance then attests the new SQL for the old numbers** — `snapshots.py:39`. `SnapshotStore._filename` keys on `(query_name, grain, kind, start, end)`. For `warehouse` the query *is* the metric's own `sql:` block; for `dbt` it is the node's `bind:` block. Both fully determine the returned values; neither is in the key. Edit a query to exclude refunds, restart, and the server serves the pre-edit numbers forever. **Fix:** add a `definition_sha` to the `manifest.json` record, compare on read, warn-and-refetch on mismatch. **Shipped:** `definition_sha` fingerprints the provider-side definition itself (window-independent — `query_provenance` was rejected as the source because its dbt output is generated per window, so the same binding would fingerprint differently per process and turn every hit into a miss, and `read_sliced` serves any stored window covering the request so its fingerprint cannot mention one). Computed once per call *before* the inner fetch, so a hit and the record it would be written under can never disagree. Sliced path covered. Pre-fingerprint records are served with one warning per file naming `BREAKDOWN_REFRESH=1`: refusing them would break every committed snapshot dir and every snapshot-only deployment, which have no provider to refetch from — the sin here was the silence, not the serving

**Why:** **The provenance inversion is worse than the staleness.** `SnapshotFetcher` delegates `query_provenance` straight through (`snapshots.py:163-173`), so the UI's *show query* panel displays the refund-excluding SQL beside the refund-including number — [2.11](#horizon-2--make-it-repeatable-a-stranger-can-onboard) exists so a reader can verify a number the engine can't otherwise defend, and here it certifies a wrong one instead. This sits squarely in the path of a first deployment, because a first deployment *is* iterative tree authoring against a live snapshot dir, and nothing in `doctor`, `/health`, the manifest or the logs says anything is stale. The `definition_sha` fix repairs both: a hit can only be served when the statement shown is the statement that produced it


## C17

**Status at compression:** ✅

**A zero denominator in a formula is an unhandled 500 — and a NaN the agent payload turns into `null`** — `rca.py`. `shapley_attribution` evaluated a formula node with no finiteness guard. Two failures in sequence, and the first was invisible until it was reproduced: `eval_formula` runs under `{"__builtins__": {}}`, and numpy's divide-by-zero *warning* machinery resolves `__import__` from the calling frame's globals, so the very first zero denominator died with **`KeyError: '__import__'`** — a 500 naming nothing about the tree, the node or the zero. Suppress the warning and the NaN propagates instead: `baseline`, `gap`, every attribution, every `ci_95`, `unexplained`, `interaction` and every `ranked_causes` score go non-finite, reaching Starlette's `allow_nan=False` encoder as a second unhandled 500 — and over MCP `round_floats` turns each one into `null`, handing an agent a decomposition of nothing. The NaN also escaped `_rank_causes`' clamp, because `min(abs(nan), 1.0)` is `nan`. **Shipped:** `eval_formula` silences numpy's FP conditions (the sandbox is untouched — re-adding `__import__` would have been the wrong fix and is warned against in the docstring); a `NonFiniteAttribution` subclass carries a diagnostic naming each offending parent series, its window, and the dates (capped at five, like `_align_to_spine`); the bootstrap drops non-finite replicates before `np.percentile` and withholds the interval below `_MIN_CI_REPLICATES`, reporting `ci_status: "nonfinite_bootstrap_replicates"`; a non-finite share weighs 0.0 in `_rank_causes`; and an ancestor that fails this way degrades to `status: "attribution_failed"` with its own `gap` still reported, rather than taking the tree down

**Why:** The trigger is not exotic: `formula: "revenue / order_count"` is the README's own documented shape, `_align_to_spine` *manufactures* the zero by design for a `kind: flow` denominator, and a seasonal business produces off-season zeros naturally. This is the third instance of a policy chosen carefully in one file and not propagated: `slices.py:530-534` already filtered non-finite values before the encoder, with a comment naming this exact failure, and `rca.py` never got it


## C18

**Status at compression:** ✅

**A metric that started mid-window is fabricated as zeros, silently** — `data_fetch.py`. `_align_to_spine` computes `interior` as the NaN periods strictly *after* `first_valid_index`, so periods **before** the source's first row fall outside `interior` by construction and are zero-filled by the `kind: flow` branch with **no log line at all**. Reproduced: a source whose first row is 2024-01-20, fetched from 2024-01-01, returns 22 rows of which **19 are invented `0.0`** and nothing is said. The fit then trains on them — a manufactured level shift and a manufactured trend, on a node RCA will rank as a cause. Interior gaps warn and name their periods; `stock` raises (nothing to forward-fill from) and `rate` raises (a rate cannot be invented); `flow` alone was silent. **Shipped:** a warning naming the metric, the count, the fabricated range, up to five periods and what it does to the fit. **Trimming the leading run was considered and rejected on a concrete downstream argument**: per-grain frames inner-join in `build_grained`, so trimming one late-starting node would delete those periods for *every* metric at that grain and `_validate_coverage` would then refuse reference windows tree-wide — a whole tree losing January because one node launched in March. The honest version narrows only the late node's own window, which needs a per-metric window the frames do not carry; recorded as the follow-up

**Why:** The **fifth** silent-wrong-number defect at the provider boundary, and it was sitting inside the shared contract that [C1](#horizon-0--correctness-numbers-the-engine-cant-defend)/[C2](#horizon-0--correctness-numbers-the-engine-cant-defend) built to end exactly this class. It is also the one most likely to meet a *first* client, whose metrics are precisely the ones that start partway into the loaded window — a product launched in March, a channel switched on in week 3. Filed as medium by the review that found it, which is the more interesting fact: a silent fabrication reads as a nicety until you notice the fit trains on it


## C19

**Status at compression:** ✅

**`prob_same_direction` saturated at 1.0 and rendered as certainty** — the statistic is `max((x>0).mean(), (x<0).mean())` over 500 bootstrap replicates, so its representable values are k/500 and there is nothing between 0.998 and 1; it published the saturated 1.0 and rendered `P(dir) 100.0%` on 21 of the reference tree's 105 nodes — most likely exactly where the evidence is thinnest, while one line away `rca.py` withheld a degenerate probability as "a confidence read off no information". **Shipped 2026-08-13 (PR #66):** one shared estimator caps at `1 − 1/_N_BOOT` with `prob_same_direction_censored: true` beside the ceiling (present only when it saturated), both renderers print `>99.8%` — *truncated*, not rounded, because `(0.9995).toFixed(1)` is "100.0" — and an exact propagation from a pinned intervention keeps its honest 1.0. Invariant: every published direction probability lies in `[0.5, 1 − 1/_N_BOOT]`

**Why:** C5's "a saturated clamp reads as certainty," on the probability side. Found by running the demo trees and reading the output (`read-the-numbers`), not by either hostile review — both had the mechanism in hand


## C20

**Status at compression:** ✅

**The export was missing the two facts its reader most needs** — the static report omitted the fit window on the one node flagged *suspect fit* (the live header shows it; the export is where the reader cannot hover), and a contribution carrying `lag`/`parent_windows` was measured over a *different window* than the section header names, silently, on both surfaces — lagged edges being the demo's signature feature. **Shipped 2026-08-13 (PR #66):** live gets a `lag` chip with the shifted windows in its tooltip; the export prints both outright, because a tooltip is simply absent from a static report

**Why:** 1.5's export is "the thing an analysis becomes when it leaves the app" — it circulates without its author, so a fact present only on hover is absent from the artifact that gets acted on


## C21

**Status at compression:** ✅

**An absent `direction` became a claim** — the parser defaulted `direction` to `up_is_good` and `/dag` serializes with `model_dump()`, so the default reached the browser indistinguishable from a declaration and `app.js`'s own fallback could never fire: `churn_arpu` rose 18.5% and rendered **green — "improved"** — while carrying 27.3% of the damage on a node down 32.1%. **Shipped 2026-08-13 (PR #66):** the field is `Optional`, defaulting to `None`; undeclared survives serialization and renders like `neutral` (arrow and sign, no good/bad colour) with a legend row so an untinted card does not read as missing ink. The lesson is cited by [1.11](#horizon-1--prove-it-a-trustworthy-reproducible-rca)'s `no_denominator` design: presence must survive `model_dump()`, so `model_fields_set` is not a serialization mechanism

**Why:** The honesty posture inverted in the one surface a client looks at, from an honest payload — the fifth-rule class. The UI could not do better with that payload, so the fix belonged at the boundary


## C22

**Status at compression:** ✅

**A cleared date field was an unhandled 500** — `pd.Timestamp("")` is `NaT`, which satisfies a `str` annotation, survives every `is None` guard and reaches `snap_window`, where `NaT.normalize()` is an `AttributeError`; `analysis_start=banana` 422'd correctly, which is why the empty string went unnoticed — two routes ran the ISO check inline and their four siblings had not. **Shipped 2026-08-13 (PR #66):** every date parameter is one annotated type (`Annotated[IsoDate, Query(...)]`), `ScenarioRequest` carries the body half, `grains.to_date` refuses `NaT` in the engine. Invariant: no date parameter on any route can produce a 5xx for any of five bad shapes

**Why:** The same policy-at-one-call-site shape as everything else in this table, on the input boundary rather than the output one


## C23

**Status at compression:** ✅

**The sliced fetch path never got the shared date contract — a tz-aware sliced frame becomes an all-zero panel** — `_sliced_long` (`data_fetch.py:521-551`), used by both `cloud` and `local` sliced fetches, calls `_floor_labels` but never `_to_naive_dates`; the `dbt` provider's sliced path *does* call it (`dbt_provider.py:479`) — the C1 policy propagated to one of three. Downstream, `slices._fill_by_kind` (`engine/slices.py:124-134`) reindexes the tz-aware frame against the tz-naive spine, which pandas answers with **silent all-NaN**, and the flow branch `fillna(0.0)`s it: every slice zero, `baseline = actual = gap = 0`. Reconciliation against the (correct) unsliced series flags `discrepant`, so it is not fully silent — but the on-screen numbers are fabricated, which is verbatim the C1 symptom in a surface C1 never swept. Same row, same surface: `_fill_by_kind` is a **second, independent implementation** of the kind-aware fill with no log line at all (C18's shape one layer up) and the *opposite* stock policy (a leading gap zero-fills where `_align_to_spine` raises); `_pivot` (`:119`) silently **sums** duplicate `(date, slice)` rows where the unsliced path treats a duplicated date as a hard grain-violation error; `_rate_attribution` (`:734`) silently fills missing weight periods; and `SnapshotFetcher.fetch_metric_sliced` (`snapshots.py:512-521`) serves a sliced hit with no `_realign_snapshot` equivalent. **Shipped 2026-08-17**, all four parts: the `_to_naive_dates` call in `_sliced_long` (same warning as the metric path); the rule-1 invariant extended to enumerate `fetch_metric_sliced` (the mock's exemption asserts its *reason*, and a guard pins the coercion inside `_sliced_long` itself); `_pivot` now **refuses** duplicate `(date, slice)` rows, naming the pairs, instead of silently summing; and `_fill_by_kind`'s divergence from `_align_to_spine` is *chosen in writing* — a slice legitimately starts mid-window — with every fill at the layer counted and logged, the weight frame's included. Not built: a full `_align_sliced_to_spine` sibling (partial-edge drop, trailing trim for sliced frames) — the row's "consider", left until a real sliced frame needs it

**Why:** The rule-1 invariant only inspects `fetch_metric`, which is how this survived: the sixth silent-wrong-number defect at a date-alignment seam, found by asking where else the C1/C2/C18 contract *doesn't* reach. Slicing is the feature carrying the thesis (3.2), and `cloud`/`local` are two of the three providers that have it


## C24

**Status at compression:** ✅

**A rate's slice panel can never say "localized" — the concentration verdict is dead for the showcase shape** — the UI verdict gates on `top.baseline_share != null` (`static/app.js:3065-3067`) and the rate-attribution rows (`engine/slices.py:825-836`) never emit `baseline_share`; only the sum path does (`:630`). So for every `kind: rate` dimension the panel unconditionally prints *"Not localized by ⟨dimension⟩"* no matter how concentrated the movement — and every existing rate-panel test asserts the **negative** (e.g. `tests/test_white_cube_demo.py:438`), so the suite passes for the wrong reason; no test anywhere asserts a rate panel *can* localize. Same row: the 0.25 concentration floor exists **only in the browser** (hardcoded at `app.js:3066`, hand-mirrored in a test helper) — the payload and MCP publish no `localized` verdict and no threshold, so an MCP consumer, holding `prob_concentrated` (which gates on the bootstrap, a different question), will confidently name the top slice exactly where the UI declines to. **Shipped 2026-08-17**, exactly that shape: rate rows carry `baseline_share`; the verdict is computed beside the numbers (`_localization`) and published as `localized` + `localization_threshold`; `app.js` reads the published field instead of recomputing; the demo suite's `ui_localized` helper reads the same field so the three consumers cannot drift apart again; `compact_slice` carries it (with the 3.8 trio — `additivity`, `overlap`, `entity_flows` — and `how_to_read` clauses, closing the audit's MCP-payload finding in the same pass); withheld shares still force `localized: false`; and the positive assertion exists (`test_a_concentrated_rate_slice_can_be_localized`)

**Why:** "Churn rate fell, concentrated in EMEA" is the product's showcase sentence, and the panel is structurally incapable of saying it. Fifth-rule class — no JS runner, so it survives until someone opens the UI on a concentrated rate and looks, which is exactly what the 2026-08-17 audit did


## C25

**Status at compression:** ✅

**`/simulate` is the surface the honesty policies stopped short of** — two halves, one surface. *(a)* A rate's baseline is computed through `node_window_value` (arithmetic right, and the AST invariant passes) but published with **no `window_aggregate`/`window_aggregate_reason`** (`engine/simulate.py:663-688`, `:755-770`); the what-if UI renders the bare number (`app.js:4127`, `:4154` never call `windowBasisHtml`) and `WHATIF_HOW_TO_READ` has no clause — violating [1.11](#horizon-1--prove-it-a-trustworthy-reproducible-rca)'s own rule, "labelled where the number is read, not only in the log," on one of the two surfaces that read it. *(b)* The scenario result returns to Starlette's `allow_nan=False` encoder with **no non-finite sweep** (`api/main.py:1847-1882`) — the 2026-08-12 review's L4, and a live violation of AGENTS.md rule 3 *after* the rule was written down with a claimed structural test; one zero denominator in an unbounded cold-start ratio draw ([C7](#horizon-0--correctness-numbers-the-engine-cant-defend)) away from an unhandled 500. **Shipped 2026-08-17.** *(a)* `window_aggregate`/`window_aggregate_reason` ride on both simulate node shapes (an unaffected rate still shows a baseline), rendered via the existing `windowBasisHtml()` in the card and the per-node table, carried by `compact_scenario`, with a `WHATIF_HOW_TO_READ` clause; cold start stays deliberately unlabelled — its baselines are declared beliefs, which its own caveats already label. *(b)* a final `_refuse_non_finite` pass raises a ValueError naming the offending nodes (the API's 422). Refusal rather than per-node degradation, on an argument worth keeping: RCA degrades per node because a tree's nodes are independent; a scenario's deltas *propagate*, so one non-finite node contaminates its whole downstream and the honest unit of refusal is the scenario

**Why:** The third instance of the C17 pattern by the project's own count — `slices.py` sanitized, then `rca.py` learned it, and `simulate.py` never did — and the labelling half is 1.11's policy failing its first propagation test. Both halves are hours, not days


## C26

**Status at compression:** ✅

**`non_physical` is a one-sided check, and a rate has two impossible sides** — `engine/simulate.py:782` fires the flag only on `simulated < 0 and hist["hist_min"] >= 0`. Measured 2026-08-22 on the White Cube demo, baseline `2026-06-29 → 2026-07-26`: `member_activity_rate` +300% simulates to **1.025** — more members active than exist — and the response carries one `extrapolation` warning ("above the historical max 0.3162") and **no `non_physical`**, while the very same run correctly flags `non_physical` on `customer_churn_rate`, `churned_subscriptions` and `churned_mrr` for going negative. Two impossibilities, one flagged as impossible and one as merely unusual. The asymmetry is invisible today only because the tour's scripted absurd lever pushes churn *down* past zero; before the 2026-08-22 generator fix a routine **+20%** on activity would have landed at 1.11, so the demo was one plausible click from printing it. This is [C25](#horizon-0--correctness-numbers-the-engine-cant-defend)'s finding one door further along — the honesty policy exists in `simulate.py`, is reasoned about in place, and covers one bound of two. **Shipped 2026-08-27, and the row's own scope was wrong** — it read the ceiling off a declared `denominator`, on the premise that "a rate with a denominator is a share of that denominator". It is not. `denominator` says only how a rate *aggregates over time* (Σnum / Σden), and the repo's own trees are full of rates that declare one and legitimately pass 1: `average_order_value` (`denominator: order_count`, ~$182 an order — measured over the tree's own loaded window) in the **bundled default tree**, plus `avg_price`, `average_upsell_mrr`, `sent_emails_per_contact` ("a per-unit intensity, not a count") and `trial_days_active` — which declares the *same* denominator as the two share-rates either side of it. Implementing the row as written would have printed "$182 per order is physically impossible" on `jaffle_shop_tree.yml` — measured: a +10% AOV lever simulates it to 203.5, and would have missed its own measured case: `member_activity_rate` declares `no_denominator` (its denominator is member-days, deliberately not a tree metric) and is a share all the same. Two other candidate signals fail on one counterexample each — `format.style: percent` is presentation-only and net dollar retention is a percentage *designed* to exceed 100%, and `plausible` means plausible, not possible. **So the ceiling is declared, not inferred**: a new rate-only `share: true` field says the node is a proportion, `_STRUCTURAL_BOUNDS` maps it to `[0, 1]`, and `_non_physical_warning` — the one place in the module that calls a value impossible — applies it at both ends, in both modes, without reading `hist` at all; the historical floor stays exactly as it was for nodes that declare nothing, and deliberately grows no ceiling twin, because "never observed above X" is a fact about the sample and belongs to `extrapolation`. The declaration is **checked back against the data at load** (`_check_declared_shares`, beside `_check_identities`): a `share: true` node whose own history already leaves `[0, 1]` is named with its range, because a mis-declaration turns into a confident refusal of a possible scenario, which is this project's own worst failure mode pointed the other way. Rendering was the second half and the row understated it: `non_physical` reached only the panel-wide Warnings list, so the card *and* the per-node row rendered clean — and the intervened node carrying the impossible value is usually not a sink, so it appeared nowhere else. It now rides per node in the payload beside `extrapolation`, through `compact_scenario` (an agent holding only `extrapolation: true` cannot tell "unprecedented" from "impossible", and the two want different next moves), onto the outcome card and as a named chip on the table row. Five invariants carry it, all failing against the pre-fix tree: every entry in the bounds table has both ends, `non_physical` is decided in exactly one function, a declared bound fires on both sides against a history that would happily permit the value, an undeclared rate with a denominator gets no ceiling, and both surfaces that publish the weaker verdict publish the stronger. White Cube declares `share: true` on its five share rates and pointedly not on `trial_days_active`; **the 106-metric reference tree was left undeclared on purpose** — half its rates are the shapes that break the rule (open rate, CTR and link-view rate all exceed 1 wherever the source counts total events rather than distinct people), and inventing 28 claims to fill a column is the opposite of what the field is for

**Why:** The what-if tab's pitch is the sentence the guided tour scripts out loud: *it is telling you the scenario is nonsense rather than returning a confident number.* That sentence was true in one direction and false in the other, and "103% of members were active" is exactly the output a prospect screenshots. Rule 1's shape — a boundary that refuses on one side and approximates on the other, no stated reason. The sting is in the fix: the row had *already decided* which field implied the bound, and reading the trees rather than the row is what caught it. A scope sentence is a hypothesis too


## C27

**Status at compression:** ✅

**One node, two warm-ups, depending on the route you asked through** — `POST /analyze/{name}` declares `tune: int = Query(default=500, ...)` while `run_rca` and `run_scenario` take `fit_metric`'s own `tune=1000`, so the same node fitted over the same window returns a posterior drawn after a different warm-up depending on whether the caller came through the single-metric route or an analysis. NUTS warm-up is where the sampler adapts its step size and mass matrix, so this is not a performance knob with a cosmetic tail — it is two different adaptation budgets producing two defensible-but-unequal posteriors for one question, and nothing in either payload says which one the reader got. It predates [S2](#statistical-rigor-s--a-standing-workstream) and was harmless while `/analyze` was the only NUTS path and the analysis routes ran ADVI; S2's Option C put every route on NUTS and so put both budgets on the same sampler. Deliberately **not** fixed in that change: standardizing the value moves every sampler-derived figure the demo suite and the guided tour pin, which is the re-measure-and-re-pin pass S2 had just completed, and folding a second one in would have made the flip's own numbers unreviewable. Pick one budget, justify it (1000 is `fit_metric`'s default and the more conservative), propagate it to every call site, and re-pin in one pass. Rule 1's shape at the API boundary rather than the provider one: two spellings of one policy, neither wrong on its own, no stated reason for the difference Shipped, and **the row above named only `tune` — the split was wider**. `draws` had diverged the other way (`fit_metric` 1000, every route 500), `chains` agreed by luck rather than by construction, and `app.js` told every reader of the Metric tab "after 1,000 discarded tuning steps" above a fit that ran 500 — the fifth rule's shape, sitting in the surface the four rules' reviews both stopped short of. The budget is now four named constants in `breakdown/engine/model.py` (`NUTS_DRAWS = 500`, `NUTS_TUNE = 1000`, `NUTS_CHAINS = 4`, `ADVI_ITERATIONS = 20_000`) that `run_rca`, `run_scenario`, `POST /analyze/{name}`'s three `Query(default=)`, `app.js` and `docs/api-reference.md` all read. `vi_iterations` had **not** split — nothing overrides it and no route exposes it — and was hoisted anyway, because one spelling today is exactly what `tune` had before `/analyze` grew its own. **Measurement did not pick the value**: 5 seeds x 4 probabilistic nodes of `b2b_mrr_tree.yml` at tune 500 vs 1000 (draws=500, 4 chains) split two nodes better and two worse, with the seed-to-seed spread at *fixed* settings (3 to 196 divergences on `organic_traffic_conversion_rate`) far larger than the gap between the budgets. So the tie broke on cost asymmetry and on honesty: standardizing `tune` **up** moves no RCA or what-if figure, costs ~15-30% wall clock on `/analyze` alone (measured 1.93s -> 2.45s on the demo tree's `trial_conversion_rate`), and makes the UI's own sentence true; standardizing `draws` **down** to the 500 every route already ran keeps the 27.0 MB/fit that `MAX_CACHED_TRACE_BYTES` is sized against (1000 would halve the cache from ~19 fits to ~9) and changes no caller, since every one in the repo passes `draws` explicitly. Bulk ESS at 500 x 4 measured 213-921 against the 100 that flags a fit `suspect`. Nothing was re-pinned because nothing moved. Four structural tests in `test_project_invariants.py` (`test_the_sampler_budget_is_defined_exactly_once`, `test_no_sampler_budget_is_written_as_a_literal` — which AST-walks `engine/`, `api/`, `mcp/server.py`, `cli.py` and `doctor.py` for a literal at any call site, parameter default or `Query(default=)` — plus the two that read the numbers back out of `app.js` and `docs/api-reference.md`); verified failing against the pre-fix tree, where the literal scan enumerated all nine sites. Also corrected in passing: `api/trees.py`'s byte-budget comment still cited the pre-S2 13.4 MB ADVI figure and "about 38" cached fits, which the docs had been re-measured to 27.0 MB and ~19 but the code comment had not

**Why:** The engine is stateless and a fit is supposed to be a pure function of (DAG, data, target). Two routes that disagree on a sampler parameter break that promise quietly — the numbers differ, both look reasonable, and the only tell is which URL was called


## C28

**Status at compression:** ✅

**Every MCP tool error collapsed to `Error executing tool <name>` the day the SDK hardened** — `mcp` 2.1.0 (PyPI, 2026-08-24T19:04:29) split a tool failure in two: `ToolError` is *anticipated* and its message is handed to the caller as an `isError` result, everything else is a crash whose text stays in the server log (`mcp/server/mcpserver/tools/base.py`: `raise UnexpectedToolError(f"Error executing tool {self.name}")`). 2.0.0 had forwarded `str(e)` for every exception alike, so `mcp/server.py`'s six refusals — raising `ValueError`/`RuntimeError` at `:72,79,85,95,102,130,373` — had been reaching callers **by accident**, and all six went opaque at once. `pyproject.toml` declares `mcp>=2.0.0`, so this was live for anyone running `pip install metric-breakdown` from that timestamp; `uv.lock` pinned 2.0.0, so every locked CI job stayed green and the `sdist` and `base-install` jobs — which resolve fresh — were the only things that saw it. **Shipped 2026-08-24**, as one construction that satisfies both versions rather than a version branch: this module's own guards raise `ToolError` at the point they decide, and `@_surface_refusals` converts what is raised deeper (engine window/scenario validation, `SliceNotSupported`) where the raise site knows nothing about MCP and shouldn't. **The convertible set is not a new judgement** — it is `api/main.py`'s, one file over, where exactly `ValueError` and `SliceNotSupported` become a 422 carrying `str(e)`; a `KeyError` on an engine internal stays a crash on purpose. Two invariants carry it, both failing on the pre-fix code against *either* SDK version, because the five message-text assertions that broke could only ever notice after a release: every `@mcp.tool()` is enumerated and must also carry the wrapper, and no raise in the module may be a bare `ValueError`/`RuntimeError`. `uv.lock` moved to 2.1.0 in the same change — a lock pinning the version users are no longer getting is the blindness that let this land — and the dependency range is deliberately **not** capped: an upper bound would have hidden this from the fresh-resolve jobs while denying users the current SDK

**Why:** Not a wrong number, which is why it is worth recording next to ones that are: the consumer is an AI assistant, and it has no server log to open. `Error executing tool run_rca` does not say the tree has no data provider, so the model cannot correct the metric name, switch to `run_whatif`, or move the window — it can only guess, which is the failure this project exists to avoid. Rule 1's shape at the agent boundary: a refusal that stopped naming what it refused. The detection story is the other half — an unbounded range plus a job that resolves dependencies fresh turned a silent user-facing regression into a red build within hours


## C29

**Status at compression:** ✅

**The posterior attribution branch publishes NaN** — a `kind: rate` parent with a zero-denominator period inside the analysis window but outside the fit window reaches `estimate`, `ci_95` and `prob_same_direction` unfiltered; `[nan, nan]` passes the degeneracy guard (a NaN comparison is False) and Starlette's `allow_nan=False` turns the payload into an unhandled 500. The formula branch of the same function raises `NonFiniteAttribution` and `_ci` filters to finite — the posterior branch, one `elif` away, does neither. **Shipped 2026-08-31** with C30: the posterior branch refuses by name *before* the math — `_refuse_nonfinite_parent_windows` raises the same `NonFiniteAttribution` the formula branch has raised since C17 (degrading to `attribution_failed` off-target, a 422 naming parent and dates on-target), because filtering samples to finite would describe a quietly-censored window; `direction_fields`/`sample_summary` in the new `engine/stats.py` withhold on non-finite input as defense in depth, and the strict-encoding invariant test now drives a probabilistic node with a NaN rate parent through a stub fit (verified failing pre-fix). [Grill H1](grill_2026_08_29.md)

**Why:** Rule 3, in the one place no test looks — and someone hardened the consumer (`_hop_weights` defends against a NaN share) without hardening the producer


## C30

**Status at compression:** ✅

**C4 and C5 stopped at `rca.py`** — `slices._excess_fields` publishes zero-width `ci_95` (C4's exact defect, in a module that already imports the guarded `_sample_summary` and doesn't call it for this), and every gap test in `slices.py` and `simulate.py` is still the absolute `abs(g) < 1e-12` whose retirement is quoted in `_share_of_gap`'s own docstring — measured shares in the thousands on a $1e9 node's float residue. **Shipped 2026-08-31**: `engine/stats.py` (bootstrap, degeneracy guards, scale-relative epsilon, `direction_fields`, `share_of_gap` — public names, since three modules import them) and `engine/windows.py` (`node_window_value`, `rate_window_method`) now hold the single implementation; `slices._excess_fields` goes through the shared `sample_summary` guard, the slice response gains `ci_status: degenerate_bootstrap_spread`, and every absolute `1e-12` gap test in `slices.py`/`simulate.py` is the shared scale-relative one. [Grill H6/M8](grill_2026_08_29.md)

**Why:** Two closed C-items were open one module over the whole time; the whitepaper's "no published `ci_95` is zero-width by any route" was false when written, and its 2026-08-30 revision says so


## C31

**Status at compression:** ✅

**`GET /metrics/{name}/query` hands out the SQL that `GET /dag` just redacted** — no redaction, no token check, and with `BREAKDOWN_API_TOKEN` set alone the middleware gates only `/mcp`, so the route is fully open; `get_dag`'s docstring even points callers here. **Shipped 2026-08-31**: the route refuses (403 naming the remedy) whenever the `/dag` redaction condition holds, rather than nulling — a redacted `sql: null` is indistinguishable from `mock`'s legitimate one, which is itself rule 1's shape; `get_dag`'s docstring, `docs/deploying.md` and `compose.yaml` corrected with it. [Grill H2](grill_2026_08_29.md)

**Why:** The redaction and the leak are 40 lines apart, and `docs/deploying.md` repeats the promise the route breaks


## C32

**Status at compression:** ◐ — **closed 2026-09-14** (SQL half; account below the original row)

**The slice and flow caches are bounded by entry count, and the thing that grows is cardinality** — a high-cardinality dimension (830 days × 5,000 slice values) is 154 MB per cached raw frame, ×64 entries against the demo's 2 GB box; the generated `GROUP BY` has no LIMIT and `top_k` is applied only after the whole frame is resident. **Byte bound shipped 2026-08-31** (64 MiB per cache per tree; an entry over the whole budget is never cached, logged; the invariant test now asserts the byte bound rather than the cache's type). **The SQL half stays open**: pushing `top_k` plus an explicit `__other__` roll-up into the generated SQL — which is what caps the *transient* fetch — must reproduce `_select_slices`' ranking and the ratio fold exactly across dialects, and a hasty twin of that policy is this table's own meta-defect; it ships as its own change with a read-the-numbers pass. [Grill H3](grill_2026_08_29.md)

**Why:** Rule 2's own words: bound by the thing that actually grows — the invariant test checked the cache's *type* and never its bound

**The SQL half (2026-09-14).** `dbt_sql._rolled_up` wraps the sliced query: rank each slice by Σ|value| over the periods inside the two grain-snapped windows (the engine ranks by the mean over exactly that union after zero-filling flows, and the mean's denominator is common, so the order is the same; a ratio ranks by Σdenominator, the weight the engine ranks a rate by); take the k-th largest volume as the cut and return every slice within 1e-9 of it raw — exact ties and the near-ties that float summation order could flip are then decided by `_select_slices` with its own arithmetic and name tie-break, folding any extras into the same `__other__`; fold the rest as SUM per period (Σnum / Σden, 0 where Σden is 0, for a ratio — the engine's Σ(r·w)/Σw when the weight *is* the denominator, and the provider offers the ratio fold only when `_weight_is_denominator` proves that binding for binding); kept rows keep the dimension's raw value, fold rows come back NULL with `bd_other = 1`, and two constant columns carry `n_distinct`/`n_folded` so the 100-value cap and `__other__`'s `n_values` read the provider's count. `slice_attribution` treats an incoming `__other__` column as never a candidate and always folded, so the two paths meet in one column. Refused by name, and the payload's new `rollup.reason` carries the sentence: the non-`dbt` providers, stocks (forward-filled before ranking), rates not bound `agg: ratio`, rates whose weight is another metric. The snapshot layer serves an existing whole-frame snapshot as stored (`rollup.where: client`, reason names it) and never writes a rolled frame; `BREAKDOWN_SLICE_ROLLUP=client` restores whole fetches for deployments that rely on sliced snapshots. **Measured on the row's own case** (830 days × 5,000 values, DuckDB): whole frame 4,150,000 rows / 132.8 MB / 6.1 s; rolled 9,960 rows / 0.3 MB / 0.2 s. `tests/test_slice_rollup.py` runs both paths on the same data and asserts frame equality (flows) and every published number (flows and the ratio fold), across exact ties at the cut, a `values:` pin-list, a NULL dimension value, ranking restricted to the windows rather than the span, fewer slices than `top_k`, and the cardinality gate. Not in the white paper (C32 is an engineering defect, cited nowhere there); `docs/model.md` carries no C32 caveat. Known, documented edge: a pinned value on a boolean or float dimension compares on the warehouse's text rendering, so a mismatch folds it and the "pinned values not present" caveat says so.

**Read the numbers (2026-09-14).** Three servers, one request set. *White Cube* (`local` provider, committed snapshots): Story C `signups` by `country`, ref 2025-02-03→2025-03-02, an 2025-03-10→2025-04-06 — 45.25 → 49.107, gap +3.857 (+8.5%, the tour's figure), `localized` on BR at share 0.843; `__other__ (4)` −0.286; contributions sum to the gap, shares to 1.000, excesses to 0; `rollup.where: client` naming `LocalDataFetcher`. Same request on `signups` by `device` and Story A `marketing_spend` by `channel`; all three responses **byte-identical to a `main` checkout served beside it** (`rollup` aside). *B2B MRR* (mock): `new_mrr`/`region` and `average_new_mrr`/`plan_tier` over whole months, `true_trial_conversion_rate`/`region` and the stock `total_customers`/`region` over day windows — every sum reconciles, every `rollup` names the mock. *The uncommitted White Cube marketing tree on the `dbt` provider against the fake_companies DuckDB* — the only path that exercises the SQL half: `sessions`/`country` (12 distinct, 4 folded), `signups`/`country` (12/4) and `signups`/`channel` (7/0, nothing folds) with `BREAKDOWN_SLICE_ROLLUP` at its default, then the same three with `=client` on a restarted server — **byte-identical, `rollup` aside**; and `signups`/`country` on the `dbt` path reproduces the `local`-provider snapshot path's figures exactly (BR 3.25, `__other__` (4) −0.286, DE −0.821), which is a third implementation agreeing. The executed statement is visible through `GET /metrics/sessions/query?dimension=country` and is the rolled one. Rendered: the slice panel's *everything else (4)* row reads 29.0% / 16.5% / 7.74 beside the payload's 0.290 / 0.165 / 7.741. **Gaps:** no shipped tree slices a rate on the `dbt` provider, so the Σnum / Σden fold is exercised only by `tests/test_slice_rollup.py` on DuckDB; the marketing tree's `campaign` dimensions are binding-level, not tree-level, so no high-cardinality dimension was sliced live (the 5,000-value case is the measurement above, on synthetic rows). Hand-checked bounds: the first rolled query rendered its rank bounds as `'2025-02-03 00:00:00'`, which DuckDB accepts and BigQuery would not beside a DATE — fixed the same day to bare ISO days in `_slice_selection`, with a test.


## C34

**Status at compression:** ✅

**`localized: true` derived from evidence the module itself withheld** — the gate is `not top.get("noise_level")`, and `None` (withheld: single-period window, or too few finite replicates) passes it, so the panel prints "carries 97% of the gap" off two data points with every uncertainty field explicitly declined. **Shipped 2026-08-31** (with C30, whose new withheld path fed the same gate): `noise_level is False`, so only measured-and-not-noise passes; a collapsed resampling now withholds interval, probability and verdict together. [Grill H5](grill_2026_08_29.md)

**Why:** The function's docstring promises the verdict is withheld in exactly this case; the code implements neither `None` path


## C35

**Status at compression:** ✅

**The surfaces that circulate cannot name the sampler** — the RCA node payload carries no `inference_method` (only MCP publishes it, with a comment on why an agent needs it), so the RCA tab, the node cards and the exported HTML report render an ADVI fit byte-identical to a NUTS one; `ui_design_spec.md` specified the `"posterior · ADVI"` string and it was never wired, and `GET /metrics/{name}` omits the field too. *(Correction to the grill, which says "zero render sites": the Metric tab does render the sampler via `diagnostics.method` — the defect is the missing payload field plus every other surface, worst in the exported report's Methods footnote.)* **Shipped 2026-08-31** — and the second correction: by ship time the engine did emit `inference_method` per node (S3's landing carried it), so the whole defect was render-side. Every fitted node's header now reads `posterior · NUTS` / `posterior · ADVI` (`ui_design_spec`'s exact string), a clean ADVI fit shows its k̂ figure beside the label (making `docs/ui-guide.md`'s promise true), the export's Methods footnote names the sampler(s) used, `GET /metrics/{name}` carries top-level `inference_method` and `fit_end`, and the grill's invariant exists: `test_every_rca_node_field_reaches_a_render_site` enumerates `_node_out()`'s own keys against the frontend. [Grill H7](grill_2026_08_29.md)

**Why:** Fifth rule: S2 made the sampler an explicit choice, and the one fact that makes the choice legible is absent from the artifact that leaves the app without its author


## C37

**Status at compression:** ✅

**`fit_quality: "suspect"` has drifted into six wordings** — five render sites test `=== "suspect"` with hand-written, mutually inconsistent explanations (ADVI-first in two, NUTS-first in two, no cause at all in one) and no fallback, so a third engine value renders as silence; one site has the fallback chain, which is the tell. **Shipped 2026-08-31** as `fitQualityNote` in the new `disclosures.js` (cause-aware: S3's model-not-sampler wording when `ppc_status` is severe, one NUTS-first wording otherwise, unknown verdicts rendered verbatim); five drifted sites collapsed, the Metric tab keeps its richer diagnostics-side version, and the suspect-explanation invariant now expects exactly two prose sites so a third copy fails. [Grill M12](grill_2026_08_29.md)

**Why:** The lookup-table treatment exists precisely so an unknown status renders as its own words rather than nothing — every neighbouring vocabulary got it


## C38

**Status at compression:** ✅

**`run_rca` raises `RuntimeError` and every route catches only `ValueError`** — the pre-fit scoping `fit_frame` call is unguarded (the identical call 1,000 lines up wraps both), so an empty grain-join is an unhandled 500 with the diagnostic thrown away; and PyMC's `SamplingError` subclasses `RuntimeError`, so a node whose model fails to initialize propagates out instead of degrading to `fit_failed`. **Shipped 2026-08-31**: the scoping `fit_frame` call degrades a non-target node to a new `frame_unavailable` status with the reason (the target re-raises as ValueError → a 422 carrying the diagnostic); the per-node fit degrade catches RuntimeError (PyMC's `SamplingError` subclasses it); and the three analysis routes map RuntimeError to 422 like their loader neighbour always did. [Grill M1](grill_2026_08_29.md)

**Why:** Contradicts the module's own headline — "one bad node does not end the analysis"


## C39

**Status at compression:** ✅

**`run_scenario` refuses a whole scenario over an unrelated node's grain** — the fitted-baseline loop and the honesty stats iterate `dag.nodes`, not the affected subtree, so one disconnected `grain: month` node kills every sub-month scenario in a wide tree. **Shipped 2026-08-31**: only nodes in the intervention's cone may hard-fail the scenario; a node outside it whose baseline window holds no whole period (or no defined value) is omitted from `nodes` and named in `warnings` as `baseline_unavailable` — absent with a reason, rendered by the panel the UI already has. [Grill M2](grill_2026_08_29.md)

**Why:** "A process serves several trees, and they are peers" — one monthly node should not make what-if unusable for everyone else


## C41

**Status at compression:** ✅

**The process-wide `TraceStore` is mutated from worker threads with no lock — and a cancelled request leaves an orphan run writing into it** — concurrent RCAs on two trees put two threads in `__setitem__`/`_evict` unserialized (reproduced: `dictionary changed size during iteration`, and `total_bytes` drifting 12 MB *low*, which silently disarms the byte budget rule 2 exists for); separately, cancelling a request releases the async lock while the engine thread keeps running, so a second run can start beside the orphan. **Shipped 2026-08-31**: one `threading.Lock` inside `TraceStore` serializes every mutation (a 4-thread hammer test pins `total_bytes == Σsizes`); and each tree carries a thread-side `engine_guard` acquired non-blocking *inside* the worker function — contention is impossible in the ordinary flow, so hitting it means an orphaned run, answered with a 409 naming that rather than a second sampler beside it. *(Correction to the grill: starlette is not "pinned at 1.0.0" — it is not a declared dependency at all, resolved transitively via fastapi, which makes the resolver-picks-a-cancelling-version scenario live for `pip install` users, not hypothetical.)* [Grill M4+M11](grill_2026_08_29.md)

**Why:** The C8 failure class reintroduced on the writer side after being fixed for readers; the free-threaded 3.14 build turns "a few bytecodes" into routine


## C42

**Status at compression:** ✅

**`serve --host 0.0.0.0` with no token silently removes the last barrier on `/mcp`** — a non-loopback bind disables Host/DNS-rebinding validation and the bearer gate needs `BREAKDOWN_API_TOKEN`, so the Dockerfile's default CMD leaves the tools that run `run_rca`/`run_whatif` and return the whole tree open to anything that can reach the port, and nothing logs it — while the *less* dangerous fail-open combination gets a 503 and a loud startup error in the same file. **Shipped 2026-08-31** as decided 2026-08-30: an unmissable startup error-level log naming exactly what is reachable (and a matching quiet-on-loopback test, because a warning that always fires is read by nobody), plus `docs/deploying.md` and `compose.yaml`; not a refusal — `docker run` stays working out of the box. [Grill M5](grill_2026_08_29.md)

**Why:** Same file, opposite policy, no stated reason — the four rules' definition of the meta-defect


## C43

**Status at compression:** ✅

**`/health` echoes the raw exception through the one route auth deliberately leaves open** — a parse failure leaks the tree's SQL and a provider failure leaks hostnames and usernames into an unauthenticated 200 body. **Shipped 2026-08-31**: `/health` now returns `error_kind` (`parse_error` / `data_load_error` / `auth_config_error` / `discovery_error`) plus a generic sentence naming where the diagnostic lives; the exception text stays in the log and on the auth-gated `/trees` card, and the two tests that had pinned the leak now pin the classification. [Grill M6](grill_2026_08_29.md)

**Why:** The healthcheck route is public *because* it must be safe to expose, and it is the least safe body the server can produce


## C44

**Status at compression:** ✅

**`_reconciliation` crashes with numpy's words; `_window_aggregates` fabricates a zero** — an all-zero-weight window (mis-specified `weight:`, retired plan tier, filter typo) gets `zero-size array to reduction operation maximum which has no identity` where every other refusal in the module names the metric, dimension and remedy; and a window with no weight publishes `baseline: 0.0, actual: 0.0, gap: 0.0` unlabelled where `rca.node_window_value` reports `undefined_over_window` with a reason. **Shipped 2026-08-31**: a window whose declared weight sums to zero across every slice is refused before any aggregate forms, naming the metric, the weight and the remedy (with backstop guards so an empty residual can never speak numpy); and `_window_aggregates` now yields NaN — undefined, downstream-withheld — where it fabricated `0.0`. [Grill M10](grill_2026_08_29.md)

**Why:** Rule 1 inside the engine — the one substitution the grill found anywhere that is neither logged nor named, in the module C23 taught to log its fills


## 1.1

**Status at compression:** ✅

**Statistical hardening finish** (T9) — input validation, seasonality identifiability, and the example's documented pitfall. Shipped: `_validate_windows` (ordering; overlap is an error) + `_validate_coverage` (snapped windows must lie fully inside the node's own data; lagged parents checked on their *shifted* windows and reported with parent/lag/shifted dates) on both `run_rca` and `shapley_attribution`; a gap-free-spine check in `build_grained` naming up to 10 missing periods, plus an inner-join drop warning; Nyquist-filtered Fourier harmonics (`identifiable_harmonics`: keep harmonic `k` only when `2k < period`, so periods 3–4 keep one and `period < 3` is rejected at parse time) with dropped harmonics reported in `seasonality_warnings`; annual component removed from the jaffle example and the B2B MRR reference tree

**Why:** Silent-corruption guards. Every case fixed here produced a *plausible wrong number* rather than an error: a partly-covered window averaged whichever periods existed, a hole in the date spine shifted every downstream date (positional `t`, lags, bootstrap blocks), and periods 2–4 fit rank-deficient seasonal designs whose extra parameters were pure prior


## 1.7

**Status at compression:** ✅

**Per-node aggregation grain** — let a node declare its natural grain (daily flows, weekly/monthly cohort rates); resample each node to its grain before fit/attribution instead of forcing daily. Extends 1.3's `kind`/grain metadata; pairs with a two-level attribution view (window-aggregate identity as headline, per-day covariance as drill-down). Spec below; design + research in [`grain_design.md`](grain_design.md) / [`grain_research.md`](grain_research.md). Shipped in full: `grain`/`kind` schema, native-grain providers, per-grain storage, grain-aware fit/RCA/simulate with window snapping, cohort-aligned lagged identities (`formula` + `lags`), and the two-level attribution view (headline means-bridge with explicit co-movement row as the RCA default; per-parent detailed split as drill-down)

**Why:** Ratio/cohort nodes are degenerate at daily grain (ARPU on a 1-member day; conversion on a low-volume day), producing noise the bootstrap then papers over. Motivated by the New-MRR sub-tree build — see [`authoring_deterministic_decompositions.md`](authoring_deterministic_decompositions.md)


## 1.8

**Status at compression:** ✅

**Covariance-asymmetry test + fix** — per-day Shapley drops reference-window covariance from the reconstruction baseline, so `unexplained` absorbs `−cov_ref` for co-moving multiplicative factors even on exact identities. Add a characterization test, then symmetrize the baseline. Spec below. Shipped as a three-part symmetric decomposition (`φ = φ_means + φ_cov_an − φ_cov_ref`, the roadmap's option (b)): both windows evaluated per-day, `unexplained` = measurement residual only, per-parent parts exposed as `decomposition` in `GET /shapley`

**Why:** Attributions on multiplicative nodes with correlated factors under-explain by exactly the factors' reference covariance — violates "never ship a number the engine can't defend" (principle 3)


## 1.9

**Status at compression:** ○

**A stock-accumulation edge** — express `level[t] = level[t-1] + inflow[t] − outflow[t]` (subscriber base, customer count, cash) as a first-class relationship. It is an identity, so it wants exact attribution like any other `formula` node, but it is a *self*-reference: written as a formula it is a self-loop and the DAG rejects it. Needs a distinct edge type carrying the prior period's own value, plus a decision on what its Shapley decomposition attributes to (the opening level, or only the period's flows)

**Why:** Surfaced by C10. The reference tree wanted `total_email_subscribers[t] = base[t-1] + new[t] − unsub[t]`; with no way to say it, the previous author wrote `new − unsub` — the period's **net add** — and then multiplied it by send frequency, a quantity that goes negative on any day with net unsubscribes. C10 resolved this by dropping to a measured leaf stock and deleting the two flow nodes, which is correct but costs the whole explanation: the tree can no longer say *why* the base moved. Stock-and-flow is the most common shape in SaaS finance after the waterfall, and today the engine can only model it by discarding it


## 1.10

**Status at compression:** ✅

**Reference-window defaulting + history discovery** — make the reference window optional everywhere (engine, API, MCP, UI): omitted references default to the *matched adjacent block* (4× the analysis length, min 28 days, whole-week length when seasonality is in the target's scope, clamped to loaded data), echoed back with `reference_defaulted`. Surface per-node fit-window length and `seasonality_warnings` in RCA output. Add `BaseDataFetcher.earliest_date` discovery (`/meta.earliest_available`, doctor "history headroom", UI nudge to widen `--start-date`). Spec in [`reference_window_design.md`](reference_window_design.md)

**Why:** Users conflate the reference window with the training window and hand-shrink both: the fit already uses all loaded history before `analysis_start`, and the reference is only the comparison baseline — where "as long as possible" is actively wrong on a trending metric (the gap becomes "current vs long-run average" and trend absorbs it). Nothing said either thing, and nothing could say "more history exists upstream of `--start-date`"


## 1.11

**Status at compression:** ✅

**Rates that are undefined, not zero** — a rate whose denominator is legitimately zero in some periods has no value there, and the engine had no way to say so. `_align_to_spine` refused to gap-fill a rate, correctly (filling `0` asserts "the average was zero"; forward-filling asserts last period's rate applied) — but the refusal took the whole tree down, so the metric could not be served at all. Shipped in three parts. **(a) `source` is optional on a `formula` node**, and its presence is the switch: with one the node is fetched, its identity is checked against the fetched series **at load** (not only inside an analysis window), and `unexplained` means *the identity missed by this much*; without one the node is derived and `unexplained` is **0 by construction**. The two zeros are distinguishable everywhere the number appears — `unexplained_status: measured\|definitional` in the payload and over MCP, *unexplained — none by definition* in the RCA table, and a written-out caveat in the export, since a static report has no hover. A derived node may not declare `bind`, `sql`, `dimensions` or `lags`; each is refused by name (`lags` because deriving period *t* from parents at *t−lag* leaves the first periods of any window underivable). **(b) A rate declares its `denominator` at node level**, derived where unambiguous (a `num / den` formula, an agreeing `dimensions[].weight`, a `bind` ratio naming a tree metric) and warned about — never refused — where it is absent, since 43 of 52 rate metrics across this repo's trees declared one nowhere. `dimensions[].weight` now defaults *from* it, so there is one source of truth; `Parser.rates_without_denominator` is the inventory, named in the startup log and reported by `doctor`. **The three shipped trees were then swept (2026-08-13) and the count is now 8 of 52, all in the reference tree** — White Cube and jaffle declare a denominator on every rate. Sources, per node: White Cube's five come from the backing dbt project's `semantic_manifest.json`, which defines them as MetricFlow `ratio` metrics or as `num / nullif(den, 0)`; jaffle's `average_order_value` and 32 of the reference tree's come from the tree's own arithmetic, where a `count = base * rate` formula makes `base` the denominator. **The remaining 8 are deliberate, not a backlog**, so `tests/test_reference_tree.py` now pins them **by name** rather than by count: four mean durations whose cohort the tree does not carry (`time_to_lead_response`, `time_to_trial_activation`, `time_to_sent_new_business_proposal`, `new_business_opportunity_sales_cycle`), three ratios over a base that is not a metric there (`prospect_coverage`, `time_on_site`, `website_bounce_rate`), and `page_speed` — a **median**, which is not `Σnum / Σden` for any pair of series, and so the one rate here that could not have a denominator under any authoring. Each carries its reason in the YAML beside the node, and the tree's header has a DENOMINATORS block so the question is settled rather than re-litigated. **(d) The third state shipped: `no_denominator: "<reason>"`** (2026-08-13). Mandatory would have been sound if the remainder were zero; it was instead a set of rates that legitimately have none, so the fix was to make *having none* sayable rather than to force one. **A separate field, not a sentinel on `denominator`** — measured against PyYAML, `denominator: none` is the string `'none'`, `null`/`~`/empty is `None` (indistinguishable from unset) and `denominator: no` is the **boolean `False`**: three near-identical spellings, three meanings, and this repo already carries that scar (the binding join key is `key` and not `on` because `on:` parses as `True`). **And a plain field, not `model_fields_set`** — that does not survive `model_dump()`, which is how [C21](#horizon-0--correctness-numbers-the-engine-cant-defend)'s `direction` default reached the browser as a declaration; verified over `/dag`. Presence is the answer, the value is the reason, and an empty reason is refused because the reason is the whole point: it is what stops the question being re-opened, and it is what `doctor` and the payload quote. Refused beside a declared `denominator`, on a non-rate, on a rate declaring `dimensions` (blending slices needs a weight per slice), and when a derivation source names a denominator anyway — those sources are *evidence* and this field is a claim about the evidence, so the contradiction is the author's to resolve rather than the parser's to silently pick a winner in. `Parser.rates_without_denominator` split into `rates_denominator_unanswered` (the lint) and `rates_denominator_none` (name -> reason), because one list could only be read as the weaker of the two facts. **The fallback is now labelled where the number is read, not only in the log**: every rate node in an RCA response carries `window_aggregate` — `components`, `period_mean_none_exists`, `period_mean_undeclared` or `period_mean_weights_unavailable` (the fourth because a declared denominator whose series misses the window silently fell back, and labelling that `components` would have the payload misdescribe its own arithmetic) — plus `window_aggregate_reason`. The UI puts it in the *label* under the baseline → actual line ("period means — no component aggregate exists"), not a tooltip, because the export has no hover; `doctor` passes and quotes the reasons instead of advising the impossible. This also fixed the smaller honesty defect the sweep exposed: `doctor` had been telling the author to "Add `denominator: <metric>`" to all eight, which for a median cannot be done. **On whether the field can now become mandatory: the trees are ready, the schema change is not free.** All four shipped trees now answer for every rate — the sweep missed `breakdown/examples/cold_start_tree.yml`, whose `avg_price` is the denominator of `mrr = paying_customers * avg_price` and now declares `paying_customers` — and `tests/test_project_invariants.py` holds the unanswered count at zero so it cannot drift back. Requiring it of *other people's* trees is a breaking YAML-schema change, which the CHANGELOG's pre-1.0 contract puts in a minor bump, and it would reject a tree that is merely unfinished rather than wrong. It is the author's call, deliberately left open. **(c) A window's rate recomputes from its components** — `Σnum / Σden`, i.e. the denominator-weighted mean of the per-period rates, so a zero-denominator period drops out of both sums and the window rate stays defined where the per-period rate is not. Each consumer has a stated policy in [`docs/model.md`](../docs/model.md#rates-over-undefined-periods): the window aggregate excludes it, `_check_contiguous` is unaffected (contiguity is about dates, and the row stays), the fit **refuses** rather than imputes (`fit_failed`, periods named — dropping the row would re-date every later period), a formula node reading the rate reports `attribution_failed`, and a window with no defined period at all gets the new `undefined_over_window` status. The bootstrap needed nothing new: its existing non-finite-replicate withholding is the policy. **Note the row's original framing was wrong in one place** — it said `formula: "a / b"` is used by zero metrics and so the "defaults from a simple ratio" path had never fired, which is true of the shipped trees but is now the documented remedy's own shape, and that shape needed its **own** Shapley branch: for `kind: rate` with `formula: num / den` over its declared denominator the window value *is* the formula of the window aggregates, so the decomposition is the window-means bridge alone and the co-movement terms are **absent** from the payload rather than reported as zero (`aggregation: "components"` on `/shapley`) **The case for leaving it optional — and for putting the gate in `doctor` rather than the parser — is written up in [`rate_denominator_policy.md`](rate_denominator_policy.md), and its recommendation shipped as [1.12](#horizon-1--prove-it-a-trustworthy-reproducible-rca).**

**Why:** **We were not inventing a representation for this; we were failing to receive one that upstream already sends.** The White Cube dbt project writes its rates as `num / nullif(den, 0)` — the canonical MetricFlow idiom — so the semantic layer returns NULL for an undefined rate, exactly right, and breakdown refused it. Two systems each individually correct and jointly broken. Measured on the demo after the fix: all 9 of `churn_arpu`'s 113 undefined weeks are `0/0` (denominator zero — a fact), 0 are missing values, and the classification is only possible *because* (b) landed. The exposure generalizes past this tree: a rate over a **stock** denominator is safe (`customer_churn_rate`: 0 undefined of 113), a rate over a busy **flow** is usually safe (`new_arpu`: 0 of 113), and a rate over a *quiet* flow is not. The finer the grain the worse it gets, so a client on daily data hits it immediately. The consequence was larger than one tree: **the demo had been un-regenerable since C2 landed on 2026-08-05**, invisible because the snapshots are committed. Distinct from [S20](#statistical-rigor-s--a-standing-workstream), which is the same series shape from the other side: S20 is a likelihood for a series that is genuinely **zero**, this is a representation for one that is genuinely **undefined**


## 1.12

**Status at compression:** ✅

**`denominator` stays optional; the enforcement moved to `doctor`** — [`rate_denominator_policy.md`](rate_denominator_policy.md)'s recommendation, shipped rather than left as a written argument. Two parts. **`breakdown doctor`'s "rate denominators" check now `fail`s** (non-zero exit) on any rate answering neither `denominator` nor `no_denominator`, where it previously `skip`ped — the parser is unchanged and still loads such a tree, since a hard stop at load time is the wrong place for it, but `doctor` is the surface every failure path in the product points a user at, and *"can I trust this?"* is the question it exists to answer; a window value computed by the wrong arithmetic with nothing saying so is what a `skip` here was quietly allowing to pass. Verified against all four shipped trees (none newly fail — 1.11's sweep already answers every rate in each) before landing. **`dbt_bridge._translate_derived` now recognizes `num / nullif(den, 0)`**, MetricFlow's canonical safe-division idiom, rewriting it to plain `num / den` before translation instead of refusing the whole metric — closing the narrower of [2.19](#horizon-2--make-it-repeatable-a-stranger-can-onboard)'s two findings (the ratio-expression shape; `fill_nulls_with` is the larger one and is still open). Once rewritten, the metric becomes an ordinary `formula: "num / den"` rate node and needs no denominator-specific code of its own: `parser.py`'s existing `check_rate_denominator` already derives `.denominator` from that formula shape, the same machinery a hand-authored `formula: "a / b"` node goes through — confirmed with an end-to-end test running bridge output through the real `Parser`. Anything short of this exact idiom (a non-zero guard, a different function, extra arithmetic) is still refused by name, per rule 1: the boundary refuses rather than approximates

**Why:** Closes the loop the policy doc opened the same day: permissive-and-disclosed only holds up if the disclosure actually gates something, and until this shipped, an unanswered rate's only consequence anywhere in the product was a log line and a `[SKIP]` nobody's exit code noticed. The `nullif` fix is the doc's own highest-value, smallest move — it was framed as "derive it in the bridge," but tracing the code showed the derivation already existed for the `ratio` metric type; the actual gap was that the `derived` metric type's equivalent, safer idiom was being refused outright, before it ever reached that derivation


## 2.1

**Status at compression:** ✅

**Connection doctor** for dbt Cloud SL — walk the auth chain (token → host cell → environment → SL config → credential → mapping), name the missing link, emit a copy-paste remediation page for the admin steps outside our control. Shipped as `breakdown doctor --tree …`, broader than scoped: covers warehouse (auth mode → CLI → profile → connection → per-metric SQL via the real `fetch_metric`), cloud (one `client.metrics()` call proves the whole SL chain), and local; all checks run in one pass with copy-paste remediation. Landed with the deployment kit (installable CLI, Docker image, degraded startup + `/health`)

**Why:** Turns days of provisioning archaeology into minutes; is itself the onboarding demo


## 2.2

**Status at compression:** ◑

**CSV ingest + per-metric provider mixing** — a tree where some nodes come from the SL and some from direct SQL/CSV is a normal migration state (`source:` already carries a provider-qualified path). **Amended (2026-08-10): promoted from incremental convenience to foundational**, and its mechanism is now named — the per-node `bind:` block of [2.9](#horizon-2--make-it-repeatable-a-stranger-can-onboard), with `provider:` demoted to a tree-level default. Mixed *sources* is in scope; mixed *bound/unbound* nodes are not, and inherit the partially-fitted-path problem that removed 2.7 (see [`semantic_layer_connectivity_design.md`](semantic_layer_connectivity_design.md) §3). **Amended (2026-08-11): inherits the local-file on-ramp from the removed 2.12.** The mechanism already exists — a `bind:` block over `read_parquet('…')` or an inline `bind.sql`, executed by the DuckDB connector — so what remains is a provider type that reaches per-node bindings with no dbt project on disk. **CSV half shipped 2026-09-21 (#138, [`csv_onramp_design.md`](csv_onramp_design.md)).** The PR as first opened (justincfung, 39f50514) was a `DuckDBDataFetcher` under a `SqlDataFetcher` base: a second provider taking a per-metric `sql:` that returns `date, value`, the `warehouse` contract over CSV. Devon's decision (2026-09-21) was to rework it onto the `bind:` route instead, because the CSV half of this row is *this row's* remaining half — "a provider type that reaches per-node bindings with no dbt project on disk" — not a second untyped SQL provider. Three reasons, in order of weight. A `date, value` query is opaque to everything 2.9 built: no grain claim to assert (a hand-exported CSV with a duplicated `order_id` is the most likely fan-out in the product, and the query would have summed it silently), no declared dimensions to slice by (2.8 is still open on `warehouse` for exactly this reason), and no separate numerator and denominator, so a ratio could only be attributed additively — confidently wrong. Second, the on-ramp's whole promise is that the tree written against exports is the tree kept: a `bind:` block moves to a warehouse by changing `provider:`, where a DuckDB-dialect `date, value` query has to be rewritten. Third, it costs nothing: `DbtDataFetcher` never depended on a dbt artifact (`bridge_project` is called only inside `fetcher_from_project`), so the provider is a factory beside it — `connect` opens an in-memory DuckDB with one view per file — and no new fetcher class. What carried over from the original: the view registration over `read_csv_auto` / `read_parquet` with stem-collision and missing/empty-folder refusals, `data_dir` with `${ENV}` expansion and tree-relative resolution, the doctor's `data files` check, the test fixtures, and the customer guide. Two policies were set with it: a legacy top-level `sql` under `duckdb` is refused at parse with the pointer at `bind.sql` (different contracts, and a wrong shape is worse than a sentence), and the provider is never wrapped in the snapshot cache, because a snapshot keyed without a content hash would freeze an edited CSV silently (rule 1). Extracting the back half of `check_dbt` into `_check_bindings` for both providers also gave the `dbt` chain a `metric sql runs` step it never had. Left out, deliberately: MotherDuck, a single `.duckdb` file as `data_dir`, and the per-metric provider mixing that is this row's other half

**Why:** direct-SQL/warehouse provider exists; CSV ingest and per-metric mixing remain. The zero-integration on-ramp: "send a CSV, get an RCA," then migrate node-by-node to governed metrics. Tree-level `provider:` forces an all-or-nothing choice at exactly the moment a client is least able to make one


## 2.3

**Status at compression:** ○

**Tree scaffolder / bootstrapper** — enumerate SL metrics; turn `derived`/`ratio` `input_metrics` into formula edges; LLM-assisted import of latent trees (canvas exports, metric docs → draft YAML). **Amended (2026-08-10), twice over.** *(a)* The semantic-layer substrate is identified and it is not dbt Cloud: `target/semantic_manifest.json` carries names, descriptions and `ratio`/`derived` input metrics (literally formula edges), `agg` and metric type infer `kind`, `time_granularity`/`agg_time_dimension` infer `grain` — blocked on [2.10](#horizon-2--make-it-repeatable-a-stranger-can-onboard), not on a Metadata API subscription. *(b)* **Extend it past clients who have a semantic layer at all:** read the warehouse schema plus whatever SQL already exists (dbt models, BI dashboard queries) and draft the tree *and its [2.9](#horizon-2--make-it-repeatable-a-stranger-can-onboard) bindings* for human review

**Why:** Blank-YAML is the adoption killer; trees already exist in fragments. The inferred `kind`/`grain` is exactly the metadata [C10](#horizon-0--correctness-numbers-the-engine-cant-defend) found missing or wrong across 46 nodes of the reference tree — a scaffolder emitting it is worth more than one emitting structure alone. And *(b)* is the difference between a six-week prerequisite and a thirty-minute onboarding for the no-semantic-layer client, which is the largest single segment. It is only tractable because 2.9 makes the generation target twelve reviewable lines beside the node they serve, rather than semantic models in a foreign dialect with cross-references


## 2.6

**Status at compression:** ✅

**Outsider docs pass** — install guide + first-tree tutorial on public data, and a README that is a landing page rather than a manual. Planned in three stages, of which this row owns two. **Stage 1 shipped 2026-08-13:** the README was 1,707 lines / 122 KB and **71% of it was reference and operations** — the YAML reference alone was 34%, the API reference 24% — while the part that makes a stranger care ("two kinds of causal relationships") was 4%. That file is also the wheel's `METADATA` long_description, so it *is* the PyPI landing page. The two reference blocks moved to [`docs/yaml-reference.md`](../docs/yaml-reference.md) and [`docs/api-reference.md`](../docs/api-reference.md), leaving an orientation and a link; `Deploying` was reordered out of the way (a newcomer was being told how to deploy before how to author a tree) but deliberately **not** moved. README 1,707 → **769 lines**. The load-bearing part was not the move: `tests/test_readme.py` scanned one file, so relocating the examples would have silently deleted the guard built after four separate drift findings — it is now `tests/test_docs_examples.py`, parameterized over a **list** of docs, failing with the filename and line (`[yaml-reference.md:L299]`), with the route-table and skip-list assertions following per file. **Stage 2 shipped in pieces, finishing 2026-08-17:** `Deploying` → [`docs/deploying.md`](../docs/deploying.md) and the install guide (README) landed earlier; [`docs/first-tree-tutorial.md`](../docs/first-tree-tutorial.md) is the last piece — empty file → running RCA in about half an hour, **building the bundled jaffle tree from scratch** so the finished artifact is the file that ships in the wheel and every step has a known-good answer beside it. One deliberate narrowing of this row's original wording: it said "on public data", and the tutorial runs on the deterministic `mock` provider instead, because the only zero-credential real-data path would be a dbt project (a six-week ask for a first half hour) and the tutorial's whole point is that its every command runs anywhere — the real-data swap is its own section at the end. The load-bearing part, again, was the harness: the tutorial is an entry in `tests/test_docs_examples.py`'s `DOCS` list, so all 7 of its YAML blocks parse lint-free (excerpt parents stubbed and named) and both its curls replay against the exact tree and window it tells the reader to load — a tutorial whose commands the suite has already run. Writing it caught one escape in its own guard: an example fenced *inside an indented bullet* is invisible to the block extractor, which anchors at column 0; the block was flattened rather than the regex loosened. Stage 3 is [3.9](#horizon-3--make-it-findable-and-sticky-it-comes-to-you) and is gated separately, on purpose

**Why:** First impressions for anyone arriving cold — and the first impression is 122 KB of reference material on PyPI. The staging is the point: stages 1 and 2 are content moves with a bounded payoff, while a docs *site* is infrastructure (a generator, a CI job, hosting) that would otherwise ride along inside a nearly-finished content item


## 2.8

**Status at compression:** ○

**Dimensional slicing on the `warehouse` provider** — the SQL contract for a sliced fetch (`fetch_metric_sliced` returning `[date, slice, value]`), `doctor` checks for it, and the docs. Promoted out of [3.2](#horizon-3--make-it-findable-and-sticky-it-comes-to-you)'s "Remaining" because it is not a finishing touch — it is the feature carrying the thesis, missing on the one provider that needs no dbt SL

**Why:** Slicing is the bridge from *metric* to *event*: "AOV fell" is a narrowing, "AOV fell, concentrated in EMEA on iOS 18.4" is a diagnosis — and the diagnosis is what the customer was going to spend the next three hours on. `tree × slice` is the biggest pure-product differentiator (3.2), and it currently works on `mock` and dbt SL only, while 3.3 exists precisely as a hedge against thin dbt-SL adoption. That gap is worth more than the rest of this horizon


## 2.9

**Status at compression:** ✅

**Per-node binding contract** — a node binds to its source individually via a `bind:` block (`relation` or inline `sql:`, `grain_key`, `time_column`, `agg`, `numerator`/`denominator` on ratios, `entity_key` on non-additive, `dimensions` with many-to-one join paths); `provider:` demotes to a tree-level default, so existing trees are unchanged. Carries the **grain-claim assertion** — `doctor` asserts `count(*) == count(distinct grain_key)` on every resolved relation and fails the binding when they disagree — and refusal discipline: a ratio with no declared denominator, or a `count_distinct` with no `entity_key`, is a `doctor` error rather than an approximation. Hand-written bindings that shadow an importable definition also fail `doctor`, with a per-node `override: true` escape. **Amends the "our own metric definition language" non-goal**; the scope boundary and the `sql:` stop rule that holds it are in [`semantic_layer_connectivity_design.md`](semantic_layer_connectivity_design.md) §4.1 **Shipped:** `bind:` on the node with `relation`/`sql`, `grain_key`, `time_column`, `agg`, `numerator`/`denominator`, `entity_key`, `dimensions`; `provider:` demoted to a tree-level default so existing trees are unchanged. The join key is `key`, not `on` — PyYAML is YAML 1.1, where a bare `on:` parses as boolean `True` and would silently drop the key. Refusals: a ratio without a denominator, a `count_distinct` without an `entity_key`, a non-additive parent finer than its child.

**Why:** The prerequisite is the deal-killer: most prospects have no semantic layer, "come back once you've built one" is a six-week tax before first value, and what they would build serves org-wide self-serve when breakdown needs one series per node. Annotation is mandatory regardless — `kind` has no MetricFlow equivalent and is not derivable from `agg` — so the real choice is a coherent contract versus a pile of per-source overrides. The grain assertion is a differentiator by itself: MetricFlow and Cube accept declared relationships on trust, so silent fan-out is a class of wrong answers they structurally cannot catch and we can


## 2.10

**Status at compression:** ✅

**dbt binding — read the semantic manifest, generate the SQL, prove it agrees** — parse `target/semantic_manifest.json` (originally via `metricflow_semantic_interfaces`, **never** the deprecated `dbt-semantic-interfaces`, which returns new-spec metrics with no aggregation *and validates with 0 errors* — 61/61 on a real project; the models moved in-tree in [2.15](#horizon-2--make-it-repeatable-a-stranger-can-onboard)), compile the narrow measure × grain × range × dimension query with sqlglot, execute over the project's own `profiles.yml`. **Zero new credentials, no dbt Cloud, no SL credential, no plan tier** — `dbt parse` on dbt Core writes the artifact. **Amended (2026-08-10): differential verification split out to 2.14**, which is where `--verify-against-metricflow` now lives — it could not be built honestly alongside the rest, because `mf` dies on import on Python 3.14 (dbt-core's mashumaro error, the breakage the README documents), leaving no MetricFlow to test against. v1 = simple + ratio + derived-without-offset; **the `+ filters` this row claimed until 2026-08-12 was never true** — the manifest models didn't declare `filter` and `_Node` ignores extras, so filtered metrics translated *filterless* and served the whole relation ([C15](#horizon-0--correctness-numbers-the-engine-cant-defend)). They were refused by name until [2.17](#horizon-2--make-it-repeatable-a-stranger-can-onboard) shipped filter resolution, so the coverage line now reads **simple + ratio + derived-without-offset, plus filters resolving to the measure's own relation** — a filter reaching across a join or into a time dimension is still refused by name; `count_distinct` marked non-re-aggregable and refused by `resample_up`; conversion metrics and `non_additive_dimension` diagnosed by name. Per [`semantic_layer_connectivity_design.md`](semantic_layer_connectivity_design.md) **Shipped:** `dbt_bridge` (manifest → bindings), `dbt_sql` (bindings → dialect SQL), `dbt_provider` (profiles.yml → connection → aligned series), and a six-step `doctor` chain ending in the grain claim. Verified end to end against a real Databricks warehouse. Two bugs only the warehouse could find: Spark's `trunc` returns NULL for DAY, so day grain was unusable until every expression was parsed in the target dialect; and a quoted `"date"` is an identifier on DuckDB but a string literal on Spark and BigQuery. Differential verification remains [2.14](#horizon-2--make-it-repeatable-a-stranger-can-onboard). **Extended 2026-08-11 with a BigQuery connector**, which is the shape follow-on work here takes: `ADAPTER_DIALECTS` and the ISOWEEK override meant BigQuery *SQL* had been generated correctly since this row shipped, and `CONNECTORS` was the only thing missing — so a BigQuery shop was pushed onto `local` and its `mf` subprocess (and a sidecar env, since the MetricFlow route pins dbt-core) by one absent function. Worth stating as a rule: **generation and execution ship separately here, and a mapped dialect is not a supported warehouse.** The remaining unmapped-to-unconnectable gaps are Redshift, Spark, Trino, Athena and ClickHouse. **BigQuery is still on the wrong side of that rule, 2026-08-13.** Dialect mapped since this row shipped, connector 2026-08-11, truncation corrected 2026-08-12 — and *nothing has ever executed against a real BigQuery*. Every BigQuery test in the suite is a refusal path or a monkeypatched client, and the three auth methods (`oauth`, `service-account`, `service-account-json`) are unexercised. Databricks has “verified end to end against a real warehouse” in this row; BigQuery does not, and the malformed day/month truncation is what that gap looks like when it goes unnoticed for two days. A plan to close it — free-tier account, loading White Cube, what to run in what order, and twelve failure predictions derived from this code — is [`bigquery_end_to_end_test_plan.md`](bigquery_end_to_end_test_plan.md). One small defect it names in passing: `check_provider_extra("dbt")` probes for `sqlglot` only, so a missing `google-cloud-bigquery` is reported as a *warehouse connection* failure whose remediation is `dbt debug` — which will pass. **Corrected 2026-08-12, and it is that rule's own bill coming due:** the claim above that "BigQuery *SQL* had been generated correctly since this row shipped" was **false**. `_TRUNC` emits the portable `DATE_TRUNC('<part>', col)` and `_parse_dialect` parses in the *target* dialect so nothing rewrites it — but BigQuery's signature is `DATE_TRUNC(date_expression, date_part)`, and only `("bigquery", "week")` had an override. Every **day- and month-grain** query generated for BigQuery was malformed, leaving week as the only usable grain, and `doctor`'s grain assertions failed too. Worse, the week override was wrong as well for the common case: BigQuery's `DATE_TRUNC` takes a `DATE`, and a dbt fact table's `agg_time_dimension` is typically a `TIMESTAMP`, so BigQuery had **no** fully working grain rather than one. Fixed by casting: `DATE_TRUNC(CAST(col AS DATE), PART)` for all three grains, correct for DATE, TIMESTAMP and DATETIME alike — type-aware `TIMESTAMP_TRUNC` was rejected because the type is not knowable here (`BindingSpec.time_column` is a bare string, MetricFlow manifests record no column data type for a dimension, and `_column()` may return an arbitrary expression). The window predicates still compare the raw column, so partition pruning is unaffected. **The test discipline is the actual lesson**: `test_dbt_sql.py` asserted on emitted *text*, which is exactly what let this through for the third time, so the fix ships with tests that parse the generated SQL in the BigQuery dialect and assert on the **parse tree** — plus a meta-test proving that parse genuinely distinguishes the broken form from the fixed one, and a cross-dialect guard so a future BigQuery fix cannot generalise and silently break DuckDB, Snowflake or Databricks.

**Why:** Both dbt paths we ship tax principle 4 in ways we cannot fix from our side: `cloud` dies on provisioning archaeology (2.1's whole existence) and excludes dbt Core shops entirely, while `local` shells out to `mf` once *per slice* behind a 120s timeout and is why the `dbt` extra is broken on Python 3.14. This is the `warehouse` provider with generated instead of hand-written SQL, which also kills warehouse-direct's only real objection — nothing is mirrored, so there is nothing to drift, and the differential check proves that rather than asserting it. Push-down looked like the safe answer and cannot serve this client: pushing down to dbt means dbt Cloud or `mf`, the two things being escaped


## 2.11

**Status at compression:** ✅

**Query provenance in the API/UI** — surface the generated SQL per fetched series and per slice; "show query" on node cards, slice panels and the RCA export **Shipped:** `GET /metrics/{name}/query` plus a `show query` toggle on the Metric tab. `sql: null` is a real answer carrying the provider's own reason — `mock` synthesizes, `local`/`cloud` never see the SQL — rather than an error. Provenance does not depend on whether a query ran: a snapshot hit serves the number without executing anything, so the response carries `executed` and generates the statement for the loaded window when nothing ran.

**Why:** Principle 3 is "never ship a number the engine can't defend", and today `warehouse` is the only provider where the user can see what was queried — because they wrote it themselves. Every other number in the product is unfalsifiable by the person being asked to trust it. Nearly free once 2.10 generates the SQL


## 2.13

**Status at compression:** ✅

**Supersede the `local` provider** — ✅ **Amended and shipped (2026-08-11).** Scoped as "retire", on the claim that 2.10 does everything `local` does. **That claim is false, and the amendment is the point:** `local` hands a metric name to MetricFlow, which plans the SQL, so it serves what the `dbt` provider refuses rather than approximates — cumulative metrics, offset windows, `min`/`max`/`median`/`percentile`, conversion metrics, `non_additive_dimension`. Measured on two real projects: 2 of 24 and 8 of 86 metrics. Shipped instead as a **per-tree** answer — `doctor`'s `dbt provider migration` check runs the bridge against the tree in front of it and either says every metric translates or names the ones that need MetricFlow — plus a README migration section stating the gap. `local` stays supported and tested; no removal release is named, and none should be while the gap exists

**Why:** Two providers solving one problem is a maintenance and docs cost, but a blanket deprecation would have been noise for the author whose tree genuinely needs MetricFlow, and actively misleading if the general claim were taken at face value. `cloud` is **not** superseded


## 2.14

**Status at compression:** ○

**Differential verification against MetricFlow** — `breakdown doctor --verify-against-metricflow` runs our generated SQL *and* MetricFlow's own compiled SQL for the same metric, grain and window, and asserts equality on real data. Makes MetricFlow a **validation-time** dependency, never a runtime one, and pins it in CI against a fixture project. Constrained to Python ≤3.13 and the `dbt` extra, since it needs `mf`. **Acceptance criteria exist now** — §6 of [`bigquery_end_to_end_test_plan.md`](bigquery_end_to_end_test_plan.md) sets them out in three tiers, with the committed White Cube parquet as the fixed oracle: a DuckDB-computed answer for every metric × grain × window, already in git, which is the stationary side of the differential. Worth carrying over its sharpest point: **a totals-only check passes a week-bucketing bug**, because `_floor_labels` relabels a Sunday-bucketed week to the previous Monday and it lands on the spine invisibly — so the comparison has to be per-period, and has to cross a New Year, where “Monday-ish” separates from genuinely ISO

**Why:** The strongest argument against generating our own SQL is that a number disagreeing with the client's dashboard is dead on arrival however right we are. Push-down was the safe-looking answer and cannot serve a dbt Core client — pushing down to dbt means dbt Cloud or `mf`, the two things [2.10](#horizon-2--make-it-repeatable-a-stranger-can-onboard) exists to escape. Proving agreement instead of assuming it is what closes the gap. Split from 2.10 rather than shipped unverified: `mf` does not import on 3.14, so there was no MetricFlow in the build environment to test against


## 2.15

**Status at compression:** ✅

**No runtime dependency on dbt Labs** — ✅ **shipped 2026-08-11.** The `dbt-bridge` extra pulled `metricflow` solely for `metricflow_semantic_interfaces`: twelve transitive packages and a `<3.15` Python ceiling for a single `parse_obj` call. The manifest is a *resolved* JSON artifact, so `breakdown/dbt_manifest.py` now models the ~19 fields the bridge reads and the extra is one package (`sqlglot`). `metricflow` moves to the dev group as a **differential oracle** — `tests/test_dbt_manifest.py` parses the same fixtures both ways, asserts every consumed field agrees, and asserts our reading survives MSI's own normalisation. Verified byte-identical bridge output on both real dbt projects (18/4/2 and 60/18/8)

**Why:** Two interested clients, zero dependents and nothing published yet — the cheapest this debt will ever be to cut. MetricFlow's open-source commitment has already wobbled once (AGPL → BSL → Apache) and the package was renamed under us mid-session (DSI → MSI), so inheriting its cadence was the wrong bet for a product whose pitch includes running on current Python. Unknown keys are still ignored, which is precisely how DSI returned new-spec metrics with no aggregation while validating clean — safe here **only** because the bridge hard-fails on a metric matching neither shape, which is why that refusal must never be relaxed


## 2.16

**Status at compression:** ✅

**Multiple metric trees** — ✅ **shipped 2026-08-12.** `--tree` accepts a directory (the `breakdown/` folder of a dbt repo), each `*.yml` a tree with its id from the filename stem. Trees are **peers** — a wide revenue tree, a team's, a feature's, one standing behind a target — and nothing prescribes a lifetime or requires a goal. The optional `tree:` block carries `title`/`description`/`owner`/`period`/`goal` (`metric`, `target`, `direction`, `deadline`), every field optional so most trees declare little or nothing and `extra='ignore'` means annotated trees already load on older builds; `goal.metric` must resolve and `goal.direction` defaults from the metric's own `direction`, disagreement being an error. Per-tree `TreeState` (`api/trees.py`) replaces the ~40 `app.state.X` reads with `BreakdownState` aliasing the **default** tree's onto `app.state`, so the whole suite passed that step untouched; per-tree lock, and the trace cap stays global via a `TraceStore` keyed `(tree_id, metric, fit_end)` with a per-tree `TraceView` speaking the engine's own key. **Lazy loading**: boot parses every tree and fetches none, so `GET /trees` is instant — except a single-file `--tree`, which still loads eagerly (lazy buys nothing with one tree), with `--eager` for a directory. Tree-scoped routes come from **one** `APIRouter` included twice (bare and `/trees/{id}`), reading the id off `request.path_params`, so the aliases cannot drift. MCP gains `list_trees` and an optional `tree` on every tool; `report_url` carries `#tree=`. UI ships the index (one flat grid of peer cards, goal progress where declared, explicit *not loaded*, per-tree error cards), the header switcher, `#tree=` parsed first, and per-tree `localStorage` keys. Designed in [`multi_tree_design.md`](multi_tree_design.md), whose goal-tree-first framing was **amended by the author on 2026-08-12** after first implementation (spec §12) — the index was regrouped from `period` to a flat grid and the copy stopped prescribing quarters. **Two further deviations, both stated in §11**: `/ui` opens the tree directly when there is exactly one (§4's "if the index is skipped" — an index of one card is a toll booth), and a goal card shows *share of target · days to deadline* rather than §7.1's "on track"/"behind", because §3 makes `period` a free-form label so the goal window's **start** is nowhere in the tree and a pace verdict would be a forecast the engine never made

**Why:** "A company can serve one **or more** trees" is the whole ask, and any of them may be durable or disposable, with a goal or without. The wide revenue tree is one lens; a marketing tree detailing channels and campaigns, a product tree about feature adoption and retention, and a tree standing behind a five-year target are others, and a focused tree can be as durable and as useful as the big one. One process per tree is the workaround today: N ports, N warm trace caches, no index, and no way to move between them. The YAML decision is the load-bearing one and is why this was specced before it was built — shipping `title:` alone would force a second, breaking change against trees that by then live in customers' repos


## 2.17

**Status at compression:** ✅

**Real filter support — `where:` on `BindingSpec`** — carry a predicate on the binding, fed by dbt's `where_sql_template`, and compile it into the generated SQL alongside the grain/window/dimension clauses. **Designed in [`filter_support_design.md`](filter_support_design.md)**, which corrects three claims this row made when it was filed. *(a)* There are no manifest-derived join paths to reuse: `_categorical_dimensions` emits **same-relation dimensions only**, deliberately, because proving a join many-to-one needs the joined model's primary entity — so v1 admits only references to the binding's own primary entity and skips the rest. *(b)* "What is missing is `BindingSpec` having anywhere to put one" understates it materially: `where_sql_template` is **Jinja, not SQL**, so the field is the small part and the resolver is the item. *(c)* Not "authorable directly for hand-written ones" — the spec makes `where:` **import-only**, since `bind.sql` already expresses every hand-written filter and a convenience field is exactly what §4.1's stop rule forbids; the new rule is that an import-only field must be fully derivable from the source artifact with no author input. Carries two `doctor` checks — the grain claim moves **post-filter**, and a new **`filters narrow`** check counts kept-vs-total rows over the probe window, failing on `kept == 0` (dialect-hostile predicate) and warning on `kept == rows` (constant-true — C15's defect through a new door). The invariant that makes v1 safe is **total resolution or skip**: every predicate resolves or the metric stays refused, so v1 is a strict superset of today's behaviour whose only failure mode is refusal. **This is v1 of three** — cross-relation references and per-input filters on ratio/derived are separate items (spec §13). **Shipped:** `BindingSpec.where` (a list of ANDed, unqualified predicates over the binding's own relation) plus a resolver in `dbt_bridge` that substitutes each `{{ Dimension('<ref>') }}` for a placeholder, parses the result **in the target dialect**, and then requires that *every* `exp.Column` in the parse tree be one of those placeholders — which is what makes total resolution literal rather than aspirational. That last check refuses a construct the spec did not anticipate and the roadmap row would have let through: a **legacy raw-SQL predicate** (`amount > 0`, one of the four serialisations C15 taught us to normalise) has no `Dimension()` call to resolve, and the name it is written with need not be the column MetricFlow resolves it to — a dimension `region` may read `customer_region` — so qualifying it against the fact relation either errors or silently means something else. It is refused, which keeps the only failure mode refusal. In `dbt_sql`, `_bounded` gained the predicate alongside the window bounds and **all five builders now route through it**, so *every diagnostic sees the same rows as the series* is structural rather than remembered. `doctor` gained `filters narrow` and a fourth `CheckResult` status: `kept == rows` **warns** rather than failing (the spec's own open question — a vacuous filter over a seven-day probe window is real and must not block a correct tree) and does not affect the exit code. Proven end to end on DuckDB: an unfiltered metric of 750.0 over 6 rows against 500.0 over the 4 rows its `is_food_order` filter keeps, with the filtered slices summing to the filtered total. **Deliberately not shipped from the spec's §12 step 5:** `where` on the `/metrics` payload. The predicate is already visible where it matters — *show query* renders the generated SQL beside the number — and putting provider-internal binding state on a node payload is a new coupling for a disclosure that exists. The `doctor` bind-step count did ship, since that is where a reader looks at startup.

**Why:** **C15 made this urgent by making it visible.** Filtered metrics used to "work" — wrongly, serving the unfiltered relation — and now they are refused by name, which is correct and is also a capability the tree author can see they don't have. The review put filters at **~80% of real trees**, and `filter` is the single most common way a dbt metric narrows a measure, so this is the difference between the dbt path serving a real project and serving a demo. It is a follow-on rather than part of C15 because C15's job was to stop serving a wrong number, and that had to ship without waiting for a binding-language change


## 2.19

**Status at compression:** ○

**`fill_nulls_with` is refused, and it is most of a real project** — [C15](#horizon-0--correctness-numbers-the-engine-cant-defend) refused four semantics-changing MetricFlow fields together, correctly: a measure declaring `fill_nulls_with: 0` means something different from the measure without it, and `BindingSpec` cannot express the difference, so serving it would be a silent wrong number under the governed metric's name. [2.17](#horizon-2--make-it-repeatable-a-stranger-can-onboard) restored `filter`, the one the review had costed at ~80% of metrics. **The cost of the other three was never costed, and it is larger than the one that was.** Measured 2026-08-13 by running `translate()` against the White Cube dbt project's real semantic manifest — the only complete dbt project in reach: **0 bindings, 5 formulas, 22 skipped**, of which **18 are `fill_nulls_with`**. The `dbt` provider cannot serve that project *at all*, on any warehouse. Three of the remaining four skips are the rate metrics, refused for a different and cheaper reason: their expressions are `num / nullif(den, 0)`, which is the canonical safe idiom, and `_SIMPLE_RATIO` recognises only `num / den` — so the *most correct* way to write a ratio in dbt is the one shape the bridge does not accept. Scope, cheapest first: teach the ratio matcher `nullif`; then decide what `fill_nulls_with` needs, which is either a `fill:` on `BindingSpec` compiled into the generated SQL (the 2.17 shape, and note `fill_nulls_with: 0` interacts with [1.11](#horizon-1--prove-it-a-trustworthy-reproducible-rca) — a filled zero and a genuinely undefined period must not become the same thing) or a documented refusal we are content to keep. `join_to_timespine` is the third and is likely the same fix. **The cheapest part shipped as part of [1.12](#horizon-1--prove-it-a-trustworthy-reproducible-rca):** `_translate_derived` now rewrites the exact `num / nullif(den, 0)` idiom to `num / den` before translation, narrowly — a different guard value or function is still refused by name. **A second, narrow slice of `fill_nulls_with` shipped 2026-08-15:** `_translate_simple` now accepts `fill_nulls_with: 0` on a `simple` metric whose resolved aggregation is flow-shaped (everything `AGG_MAP` supports except `average`) — proven safe rather than assumed, because `data_fetch.py` already zero-fills every missing period of a `kind: flow` node, so accepting or refusing this exact case produces the identical series; refusing it bought nothing. **One correction to that proof (2026-08-17):** "identical" holds at interior and leading gaps but **not at the trailing edge** — `_align_to_spine` *trims* trailing gaps before its flow fill runs, where MetricFlow's timespine would report zeros, so a lagging mart diverges at exactly the tail and `/meta.data_through` will differ from the governed metric's claimed coverage. The acceptance stands (breakdown's trim is the better answer, by C2's own reasoning); the stated safety argument was wrong at one edge, and the docstring at `dbt_bridge.py:623-629` needs the same amendment. A non-zero fill, a fill on an `average` (`kind: rate`) metric — the 1.11 landmine this row already flagged — a `ratio`/`derived` metric of any kind, and bare `join_to_timespine` with no paired `fill_nulls_with` are all still refused exactly as before, unconditionally. **What this actually closes on the one real project in reach is still unmeasured** — the White Cube dbt project is external and not available from this environment, so whether most of the 18 `fill_nulls_with` skips are flow-shaped-and-zero (closed by this) or `average`/non-zero (still refused) is unknown; re-run `translate()` against it before revising the "18 of 22" estimate. `join_to_timespine` (bare) remains a fully open third construct, and a general `fill:` mechanism for non-zero/rate-shaped fills was deliberately not built — narrow acceptance of a provable coincidence, not a new capability, per the provider-boundary rule

**Why:** 2.17's row argues that filters are "the difference between the dbt path serving a real project and serving a demo". That argument was right and incomplete: on the one real project available, filters were **not** the binding constraint — `fill_nulls_with` is, by 18 metrics to 0. This is worth stating plainly because it is the second time this boundary has been sized by estimate rather than measurement, and the second time the estimate was wrong in a way that flattered the provider. Run the bridge against a real manifest before costing the next one


## 2.18

**Status at compression:** ✅

**Request-lifecycle and deployment hardening** — ✅ **shipped 2026-08-12.** The non-wrong-number half of the second review's findings, taken as one pass because they are one shape: an operation that is unbounded, or that runs somewhere it should not. **Bounded:** exact Shapley refuses above `_MAX_SHAPLEY_PARENTS = 10` parents (the enumeration is O(2ⁿ) and RCA runs it six times per formula node while holding the tree's lock — measured 10 parents ≈ 3.5s, 12 ≈ 20s, 14 ≈ 80s; the remedy is intermediate sums, which preserve the identity, and the cap matches `simulate.py`'s `_MAX_SOURCES` for the identical loop); `POST /rca/{name}/slices` refuses a window outside the loaded data *before* fetching, where a `1900-01-01 … 2100-12-31` request previously returned 422 **and** left a permanent cache entry; `slice_cache` and `flow_cache` are bounded at all (C8 bounded `traces` and never looked at its two siblings); and the trace cap became **bytes-first** — `MAX_CACHED_TRACE_BYTES = 512 MiB`, overridable — because an entry scales with the loaded window, so 256 entries measured 13.4 MB each on the demo's own 830-day window, ~3.4 GB against a 2 GB box, and no entry *count* can be made safe. **Moved off the event loop:** `GET /metrics/{name}` summarized a trace synchronously in an `async def` — 1.1s of total outage per call on an 830-day fit, scaling with `draws`, on every call because nothing memoized it; now `to_thread` plus a memo on the `FitResult` (1.19s → 0.02s on repeat). **Ordered correctly:** `run_rca` validates window coverage *before* fitting, instead of paying every ancestor's ADVI fit and then 422ing. **Degraded instead of failing whole-tree:** a node whose fit raises (a parent held identically at zero — a seasonal business's default state, and the exact shape [C4](#horizon-0--correctness-numbers-the-engine-cant-defend) was confirmed on) now reports `status: "fit_failed"` and every other node still reports. **Auth:** `BREAKDOWN_API_TOKEN` gated `/mcp` alone while `/series`, `/meta` and `/dag` answered anyone — and `/dag` serialized `sql` and `bind`, publishing fully-qualified table names and WHERE-clause logic. Now `/dag` redacts both for an unauthenticated caller whenever a token is configured, and opt-in `BREAKDOWN_REQUIRE_AUTH` extends the same bearer check to every route but `/`, `/health` and `/ui` (matched on segment boundaries), refusing to boot if set without a token rather than failing open. A non-ASCII `Authorization` header is a 401 rather than a `TypeError` 500. **UI:** the two new statuses plus `window_shorter_than_grain` render as *not analyzed* in one amber vocabulary across canvas, ranked causes, attribution detail and the exported report, and the summary strip says how many nodes in scope could not be analyzed — which matters more than it sounds, because `_rank_causes` emits every in-scope node, so a failed node can **top the ranking** while everything upstream of it silently scores 0. Fixing that surfaced a latent defect the review had not found: `applyRcaOverlay` tinted on `node.gap >= 0`, and **`null >= 0` is `true` in JavaScript**, so a node with no measured gap had always rendered green with an upward arrow — the honesty posture inverted, in the one surface a client actually looks at. Also fixed: `ci_status: "posterior_only_single_period"` had never been rendered at all, so a withheld interval read as a clean one. **MCP:** `compact_rca` shrank every non-`ok` node to `{status, grain}`, dropping the reason and the gap an `attribution_failed` node still measures — the [C9](#horizon-0--correctness-numbers-the-engine-cant-defend) failure mode through a new door, an agent-facing payload that invites the wrong narration — so both are kept now and `how_to_read` says a non-`ok` node is a gap in the analysis rather than a quiet metric

**Why:** Two viewers share one process, one lock and one cache, so every unbounded operation here is one careless request away from being everyone's outage — and the second review reached 261 cached traces, a 73,000-day provider scan and a 25-second freeze through the **public API**, without malice. The auth item is the one that changes what a deployment *is*: the operator believes the box is gated because `/mcp` returns 401, and the README did not mention the variable at all. Full gating stays opt-in because gating the data routes also gates the browser UI's own fetches, which is a hosted-mode question ([3.5](#horizon-3--make-it-findable-and-sticky-it-comes-to-you)), not a defect fix


## 2.20

**Status at compression:** ✅

**Snapshot-mode operational honesty** — the two 2026-08-12 review findings that survived every fixing pass, promoted from the archived triage because they block the first client deployment. *(a)* **`SnapshotStore.read` requires an exact window match** (`snapshots.py:139-156`) while `read_sliced`, in the same file, documents *why* serving a stored window that **contains** the request, trimmed, is correct — and does it. Same file, opposite policy, undiscussed: nudging `--end-date` by one day takes a snapshot-served deployment to `degraded` across every metric, for a config change that *shrank* the request, and a first deployment is precisely iterative window-fiddling against a live snapshot dir. `_sliced_candidates` is ~90% of the code needed. *(b)* **`doctor` cannot see snapshots** — `doctor.py` builds its fetcher with `_build_fetcher` directly, never `_wrap_snapshots`; the word "snapshot" appears nowhere in the file. On the snapshot-only deployment mode the README and demo both ship, `doctor` prints `[FAIL]` against a server answering perfectly, contradicting its own docstring ("proves the same code path the server will use, not a lookalike") — and since [1.12](#horizon-1--prove-it-a-trustworthy-reproducible-rca) made the exit code meaningful, it is now meaningfully wrong. The two interact: the operator sees `degraded` from (a), runs `doctor`, and gets a false FAIL from (b). **Shipped 2026-08-17, together.** *(a)* `read` shares one `_containing` scan with `read_sliced` (exact match first, then narrowest span), with one guard the sliced path also gained: a stored window whose *bounds* contain the request but whose *data* does not is a miss, not a hit — serving the empty trim would hand `_align_to_spine` nothing and a `flow` would come back as a full window of invented zeros. *(b)* snapshot-dir resolution moved into `snapshots.py` so `doctor` and `_wrap_snapshots` cannot disagree about where snapshots live; a `snapshots` check inventories per-metric coverage; **full coverage downgrades provider-chain failures to warnings that say why**, so the exit code tells the truth on a snapshot-served box; fit readiness fetches through the same snapshot-wrapped path the server uses (its "never a lookalike" docstring was false without this); and the `BREAKDOWN_START_DATE`/`END_DATE` pair the server reads counts as an explicit window, so an env-configured deployment is checked over the window it will actually load

**Why:** Neither is a wrong number; both are the tool declaring itself broken when it is not, which at a first deployment costs trust at the same rate a wrong number does — and every failure path in the product points the operator at `doctor`. Fix both together, before the deployment: ~1 day combined


## 2.21

**Status at compression:** ✅

**A localization verdict may not be headlined by the roll-up bucket** — `POST /rca/{name}/slices` publishes `localized` (the verdict the UI and MCP read verbatim since [C24](#horizon-0--correctness-numbers-the-engine-cant-defend)), and the rule behind it is excess-over-gap >= 25% on the top slice. Nothing restricts *which* slice may headline it: on story B's windows, `customer_churn_rate` by country returns `localized: true` because **`__other__`** — the top-k roll-up, not a segment — carries 26.4% excess, a hair over the bar, while the best *named* slice (US) carries 5.2% and five of nine rows are noise-flagged. Measured 2026-08-19 during the engagement-edges rework (breakdown#81); the guided tour moved its "a tier, not a geography" contrast to `churned_mrr` to route around it. The fix is a vocabulary, not a threshold tweak. "Localized in `__other__`" reads as a finding, but the reader's next move — act on the segment — does not exist, because `__other__` is the set of slices nobody enumerated; suppressing it to "not localized" is wrong the other way, because the tail genuinely did move. When the roll-up tops the ranking, say what is actually known: *concentrated in the long tail — raise `top_k` (or slice a different dimension) to see inside*, as its own verdict state. Decide it in `slices.py` where the verdict is published, so the UI, MCP and the test suite inherit one rule instead of re-deriving three. **Shipped 2026-08-22**, as a vocabulary: `_localization` publishes `localization` — `localized` / `long_tail` / `not_localized` — beside the numbers it summarizes, and the second gate is *the leader must be a segment*, so `__other__` clearing the threshold reclassifies rather than headlines. A verdict whose next move is a *setting* rather than a segment has to name the setting, so the same function publishes `localization_remedy` — one sentence, rendered by the panel and read by an agent, deliberately not a caveat (the panel already prints the verdict, and the duplicate paragraph on screen — seen by opening it — read as two findings). `localized` stays exactly the narrow "may I print *X carries N% of the gap*?" boolean and is therefore `false` under `long_tail`: a consumer written before this row is restrained rather than misled, which is the whole backward-compatibility story. The UI renders the third verdict in warn tone with `top_k` named, and — a fifth-rule fix found by opening it — the leading row is now tinted **only** under `localized`, because a tinted `__other__` row under a long-tail verdict says the opposite of the sentence above it. `SLICE_HOW_TO_READ` gains the three states and the instruction never to name `__other__` as the culprit; `compact_slice` carries all three fields. Opening the UI also caught a plain JS defect the suite could not: the new `const state` inside `sliceResultHtml` shadowed the global `state` the same function reads on its first line, so **every** RCA rendered "RCA failed: Cannot access 'state' before initialization" — no test runner, no red, exactly the gap the fifth rule names. The measured case is pinned (`test_story_b_the_churn_rate_by_country_is_a_long_tail_verdict`), and with `top_k` raised to 20 on that same window the verdict falls to `not_localized` (best named slice AU, 13.8%) — the check that `long_tail` was the honest reading and not a softened `localized`. The tour keeps its contrast on `churned_mrr`: two opposite verdicts on one node is a cleaner beat than three states, and the churn-rate panel is now scripted as the optional third-verdict demo

**Why:** "Not localized" restraint is the pitch — the demo scripts it as the reason the localized verdicts are worth believing — and a verdict that names the bucket of unenumerated leftovers as the culprit spends exactly that credibility. The marginality is its own small lesson: 26.4% against a 25% bar is a verdict that flips on draw noise, and the roll-up case is where a marginal verdict is also a meaningless one


## 3.2

**Status at compression:** ◑

**Dimensional slicing inside the tree** — attribute a node's gap across a declared dimension (geo, plan, channel), warehouse-side

**Why:** Completes the traverse + slice workflow. Flat slicing is commoditized; *tree × slice* is not — the biggest pure-product differentiator. v1 shipped per [`dimensional_slicing_design.md`](dimensional_slicing_design.md): `dimensions:` schema, exact sum/Bennet slice attribution with excess ranking, mock + SL providers, `POST /rca/{name}/slices`, MCP `slice_metric`. **UI** and **sliced snapshots** landed with the White Cube demo (3.7): a slice panel per ranked cause, lag-correct windows, and a concentration threshold so the panel says "not localized" rather than naming whatever sorted first. Remaining: automated tree×slice. **The warehouse SQL contract and its doctor checks moved to [2.8](#horizon-2--make-it-repeatable-a-stranger-can-onboard)** — they gate onboarding, not stickiness


## 3.7

**Status at compression:** ✅

**Deployable demo instance** — a hosted Breakdown over synthetic B2C SaaS data ("White Cube") with planted, ground-truth-labeled anomalies, per [`white_cube_demo_plan.md`](white_cube_demo_plan.md). **Amended (2026-08-19): the engagement-edges rework shipped** (breakdown#81 / fake_companies#3) — `new_subscriptions` became a measured cohort-aligned lagged identity over the three doors into a paid plan, and the tree carries three genuinely learnable edges (trial activation and days-active -> conversion, member activity -> churn), planted in the generator through shared engagement drivers and weekly churn sub-ticks; every tour figure re-pinned. **Closed (2026-08-22): the last open fidelity item, `dau_over_active` not meaning what it says, is fixed** (fake_companies `7a0e9b2` -> breakdown#88). The config documents the knob as *per-plan P(an active-sub user is active on a day)* (0.14 studio / 0.24 professional); `usage.py` had been multiplying it into an NHPP event *intensity* — lambda = dau x events_per_active_day, roughly 1.7–5.3 events/day — so the realized active share, P(>=1 event), ran 0.77–0.93, and the repo held two readings of one knob (`trial_activity.py`, written later, already treated it as the probability it claims to be). `usage.py` now draws each user-day the same way, Bernoulli on p_active then counts conditional on active, through shared helpers so there is one reading. Measured on the demo canvas: weekly `member_activity_rate` **0.927 -> 0.251 mean** (max 0.981 -> 0.316), off the ceiling and into a working range; weekly corr(activity, the shared `member_engagement` driver) **+0.28 -> +0.74**, so the activity->churn edge now works *because* of the construction rather than despite it; DAU/WAU 0.359 -> 0.216. The re-pin was bounded exactly as predicted — **4 of 59 committed snapshots** changed, all 11 planted stories still verify, and stories A, C, the trial-volume controls and story B's plan slice are unmoved. Story D's two engagement metrics moved (activation +34.4% -> +35.9%, days-active +71.2% -> +76.1%) because both are recomputed in dbt from `product.events`; conversion's +40.2% did not, because it comes off the lifecycle

**Why:** The pitch artifact: a link a prospect can actually use, live and auto-deployed on every push to `main`. Pulls three engine items forward as a side effect — the slicing **UI** and **sliced snapshots** (both 3.2 "Remaining"), and a bearer-token gate on `/mcp` (a down payment on 3.5). The two `⚠ known gap` notes still in the guided tour (`churn_arpu` renders uncoloured with no declared `direction`; the RCA table renders no `lag`) are product defects filed against the UI, not unfinished demo work


## 3.8

**Status at compression:** ✅

**Non-additive metrics at entity grain** — a `count_distinct` metric's slices overstate the total by their deduplication overlap, and the engine currently reports that as `reconciliation.status = "discrepant"` in red, which reads as a broken pipeline rather than as arithmetic. Three tiers by what the author declared: with `entity_key` **and** an entity-grain relation, a declared `resolve` rule (`first`/`last`/`error`, never a default) makes the assignment single-valued and the metric **exactly** additive, so the existing sum attribution runs unchanged; with `entity_key` alone, the overlap is named and quantified and contribution *shares* are withheld; with neither, trend only. Adds the **entity-flow** diagnostic — new / churned / retained / migrated, with migration netting to zero across slices exactly as a rate's `mix_total` does. Per [`non_additive_slicing_design.md`](non_additive_slicing_design.md) **Shipped in three parts.** §5 labelling: `additivity` comes from the binding, never the residual, and overlap is named rather than flagged `discrepant` — the flag now means only *unexplained* divergence. §4 resolution: `entity_grain` with a declared `resolve` (no default; `first` and `last` gave `{active: 2}` vs `{active: 1, cancelled: 1}` on the same day) makes the slices sum exactly. §6 flows: new/churned/retained/**migrated**, migration netting to zero. Verified on a real warehouse — naive 4,559 vs metric 4,484, resolved exactly 4,484, and 36 subscriptions cancelled → active. Flows are a **diagnostic beside** the attribution, never a second decomposition: they compare window-level sets, which do not reconcile to a window-mean gap (`reconciles_to_gap: false`). **Two follow-on defects found by the 2026-08-17 audit**, neither a wrong number, both propagation: *(i)* `resolve: error` is honoured in the slice query (`build_resolved_slice_query` short-circuits, saying why) and **silently executed as `last`** in the flow query — `build_entity_flow_query`'s `order = "ASC" if resolve == "first" else "DESC"` lets `error` fall through, untested in either direction; **fixed 2026-08-17** — the flow query now refuses under `error` with the remedy named (the per-period assertion says nothing about the per-window representative row this query needs), and doctor's entity-grain check separates *could-not-check* from *assertion-violated*, which it had been conflating. *(ii)* MCP's `compact_slice` drops `additivity`, `overlap` and `entity_flows` entirely, and `SLICE_HOW_TO_READ` never mentions `not_applicable` — so the consumer most likely to narrate a platform switch as two offsetting causes was the one surface that never saw the migration diagnostic built to prevent exactly that — **fixed 2026-08-17 with [C24](#horizon-0--correctness-numbers-the-engine-cant-defend)**: `compact_slice` carries `additivity`, `overlap`, `entity_flows` and the `localized` verdict, with `how_to_read` clauses for each

**Why:** Measured on a real warehouse: `active_subscription_count` sliced by status came to **2,106 against an unsliced 2,069** — 37 subscriptions that changed status inside a day, counted once in the total and once per status. The labelling is the sharper defect: [3.2](#horizon-3--make-it-findable-and-sticky-it-comes-to-you)'s reconciliation lumps a mathematical property together with a diverging query and freshness skew, so a user is told their pipeline may be broken when nothing is, *and* the flag stops being trustworthy for the cases that are real. The flows are what produce findings: a user switching platform shows −1 on iOS and +1 on web with the total unchanged, and naive slicing reports two large offsetting causes for a change that never happened


## 3.9

**Status at compression:** ○

**A documentation site** — render `docs/` as a navigable site (MkDocs Material is the default choice for a Python project of this shape; the files are already markdown in the repo, so this is a generator, a CI job and hosting rather than a rewrite). Stage 3 of the split begun in [2.6](#horizon-2--make-it-repeatable-a-stranger-can-onboard), and **filed here rather than there because its gate is different.** Stages 1 and 2 are content moves whose payoff is bounded and obvious; a site is infrastructure, and this horizon's gate — *real, recurring usage asking for it* — is the honest bar. The signal to watch for is people getting lost, or asking questions the README cannot answer at whatever size it has settled at; not that the docs would look nicer rendered

**Why:** Once `docs/` holds a reference, a tutorial and an operations guide, flat markdown on GitHub stops being navigable — no search, no sidebar, no versioning against a package whose YAML schema is its public API. But none of that is true *yet*, and building it early would spend a CI job and a hosting decision on an aesthetic. Related, and deliberately not merged into this row: the README stays the PyPI landing page whatever happens here, so it has to stand alone regardless


## S1

**Status at compression:** ✅

**Benchmark full-rank ADVI** as the RCA default — `pm.fit(method="fullrank_advi")` fits a full covariance matrix instead of a diagonal one. Measure fit time and interval width against both mean-field ADVI and NUTS on the calibration suite and the White Cube tree; adopt if the cost is acceptable — **benchmarked 2026-08-18, and the answer is no.** Full measurement in [`s1_fullrank_advi_benchmark.md`](s1_fullrank_advi_benchmark.md), reproducible via [`benchmarks/s1_fullrank_advi.py`](benchmarks/s1_fullrank_advi.py); `fit_metric` keeps `inference_method="fullrank_advi"` and the new `vi_iterations` knob as the benchmark's substrate, engine-level only

**Why:** The synthetic promise is real: at convergence (40k optimizer steps, not the engine's 20k default — at 20k every full-rank fit is `suspect` with width ~1.8× NUTS and falling) full-rank reproduces the NUTS interval on the β-vs-trend ridge to within 4% where mean-field is ~20% narrow, exactly as [`advi_vs_nuts_in_breakdown.md`](advi_vs_nuts_in_breakdown.md) predicted. **On the real tree it fails the adoption test on both axes at once**: the two seasonal White Cube nodes took ~230s each — 3.5–20× slower than NUTS *on the same node*, ~100× mean-field — and on `sessions` the converged, `ok`-ELBO full-rank interval is **7.8× the NUTS width** (over-dispersed this time; ~120 latents is where the O(d²) covariance both slows the optimizer and mis-fits). At the bundled demo's window size — 830 daily periods, ~830 trend latents — the scaling completes the verdict: **254s per fit, 23× slower than NUTS, 12× the NUTS width, ELBO clean**, while NUTS itself costs 11s there; and mean-field at its shipped 20k steps is unconverged on every 830-period fit and lands 2.1× *over*-wide, so VI error on this model is unpredictable even in direction (0.8× on the short ridge, 2.1× long, 7.8× over for full-rank on a real node). So the measurement did the opposite of retiring S2 — it produced a *second* VI variant with a measured ELBO-passes-but-wrong mode — and it repriced NUTS: 3.4s on the 130-period calibration worlds, 11–66s on real weekly nodes, cheap enough that per-node escalation (S2) is clearly affordable. Two side findings for the record: mean-field at its shipped 20k steps is `suspect` on all three real White Cube probabilistic nodes, and the `new_subscriptions` NUTS fit collapses to a ~zero-width `beta_raw` (flagged `suspect`) — investigated and explained: in the committed snapshots that edge is *exactly* deterministic (`corr(y, x.shift(1)) = 1.0`), so the posterior is a point mass (β=1, σ_obs→0), which NUTS grinds against (R̂ 4.4, ESS 4) and honestly flags, while both VI variants report a *non-zero* width on an edge with zero uncertainty. The tree's own comment promises resurrections should put the coefficient "just above 1"; the generated data delivers none on this edge, which is a demo-data fidelity note, not an engine defect. **Fixed 2026-08-19 by the White Cube engagement-edges rework**: `new_subscriptions` is now a measured cohort-aligned lagged identity over trial conversions + reactivations + direct conversions, and the demo gained three genuinely learnable probabilistic edges (trial activation and days-active → conversion, member activity → churn) planted in the generator — see [`white_cube_demo_plan.md`](white_cube_demo_plan.md)


## S4

**Status at compression:** ✅

**Parent collinearity diagnostic** — pairwise correlation (or VIF) among a node's parent regressors over the fit window; warn when the split of credit is unstable

**Why:** **Promoted (2026-08-05)** from below S3 to here. It sits on the shortest path to a wrong decision: correlated parents produce a well-determined *sum* and an unstable *split*, and the split is exactly what RCA reports — while mean-field ADVI reports a *narrow* interval around whatever arbitrary split it landed on. Nothing warns, and no test covers it (see S17). **Partly overtaken by S2 (2026-08-22):** a collinear pair is precisely a posterior ridge, so PSIS k̂ now catches it — the two-near-collinear-parents fixture in `tests/test_engine.py` measures k̂ ≈ 4.1 and flags the node. **And more of it than that, since 2026-08-24**: the default sampler is now NUTS, so the narrow-interval-around-an-arbitrary-split failure this row opens with no longer happens on the default path at all. What remains is the *diagnosis*: an exactly-sampled collinear pair reports a wide, honest interval on each parent and still does not tell the reader that the instability is a split between those two specifically. **And CI then measured how unstable, 2026-08-24.** The demo's deliberately collinear `trial_activation_rate` / `trial_days_active` pair splits story D's conversion gap **0.6804 / 0.6822 / 0.6967** across three numeric stacks from the *same seed* (macOS-arm64 py3.14, Linux py3.12, Linux py3.11 and py3.13 — the last two bit-identical to each other, so it is the BLAS and not the interpreter). A 1.6-point spread in the split, with no run-to-run variance inside a stack: the ridge is traversed differently and the answer lands somewhere else along it. The demo suite bands that figure and asserts the properties instead, and the tour says "about 70%" — but a *user* gets the number with no warning that it is the one their machine agrees with least, which is what S4 would say. S4 remains the item that says which parents are the problem. The reference tree contains the structure itself: `true_trial_conversion_rate` regresses on parents including `trial_to_pql_rate` while `product_qualified_leads` is *defined* as `true_trials × trial_to_pql_rate`. Cheap, self-contained, composes with the existing `sign_warnings` channel. **Correction (2026-08-08):** this row used to cite the reference tree as containing the structure itself — `true_trial_conversion_rate` regressing on `trial_to_pql_rate` while `product_qualified_leads` was defined as `true_trials × trial_to_pql_rate`. [C10](#horizon-0--correctness-numbers-the-engine-cant-defend) removed it, because a reference tree people copy is the wrong place to keep a known-bad structure. S4 and S17 now need a purpose-built collinear fixture instead of a live example. **Shipped 2026-08-27, and the demo is what set its thresholds.** `_collinearity_diagnostic` scores every fit's design matrix — `X` as the model sees it, z-scored, lag-shifted, in `list(dag.predecessors(...))` order — on two channels, because they catch different shapes: pairwise \|r\| names the pair, and VIF (three or more parents only; with two it is identically 1/(1-r^2)) catches the multi-way degeneracy no pair shows. Two bands each, for the reason k-hat has three: `moderate` (\|r\| >= 0.7, Dormann et al. 2013; VIF >= 5) says the pair's total is sound and the split is soft, `high` (\|r\| >= 0.9; VIF >= 10) says the split is not a measured quantity at all. Reported as `collinearity_status` / `collinearity` / `collinearity_warnings` on the fit, on every RCA node, over MCP with a `how_to_read` entry and on `explain_metric`, and in the UI (RCA header chip naming the pair inline, export caveat block, and the metric card, where the **`ok`** case is printed beside R-hat/ESS — every multi-parent node is checked, so silence there could not be told from a check that never ran). It deliberately does **not** move `fit_quality`: a collinear fit is a correct fit that is properly unsure about the split, and the unsafe act is reading one parent alone. An uncheckable design (a constant or non-finite column, 0/0 correlation) is withheld as `unavailable` with its reason, and an exactly singular parent as `vif: null, status: unbounded` — rule 3 on both. **Measured.** This row's own pair, `trial_activation_rate` / `trial_days_active`, comes out **\|r\| = 0.863** over the 62 weeks an RCA of story D fits it on (0.941 over the full 112-week window) — which is why the bands exist: a single 0.9 trip-wire would have passed in silence the one node this row was written about, whose 0.6804 / 0.6822 / 0.6967 split is the evidence above. It fires there and nowhere else in the demo (`sessions`, `trials_started`, `customer_churn_rate` have one parent each, so they carry no status at all rather than a passing one). On the reference tree the five multi-parent nodes separate cleanly: `paid_traffic_conversion_rate` 0.146 and `true_trial_conversion_rate` 0.504 `ok`; `organic_traffic_conversion_rate` 0.761 and `new_business_opportunity_win_rate` 0.841 `moderate`; `sales_qualification_rate` 0.909 with VIF 10.6 `high`. The purpose-built fixture this row and S17 needed is `tests/test_engine.py`'s existing `_ridge_frame` (\|r\| = 0.999, VIF 541) extended with `_separable_frame` (the passing case, without which the failing one proves nothing) and `_multiway_frame` (`x4 = x1+x2+x3`: every pair at ~0.58, every VIF above 100)


## S2

**Status at compression:** ✅

**A real ADVI approximation diagnostic** — PSIS-based k̂ (Yao et al., 2018) reported per fit; where k̂ is poor, auto-escalate that node to NUTS or mark its intervals unreliable in the response. **Shipped 2026-08-22, and the measurement then rewrote the second half of the item — closed 2026-08-24.** `_psis_khat` scores every variational fit through PyMC's own `sized_symbolic_logp` / `symbolic_logq` on one shared sample (so mean-field and full-rank each answer for themselves, with no per-family branch) and `arviz.psislw`; three bands (`ok` ≤ 0.5, `suspect` ≤ 0.7, `unusable` above) plus `unavailable`, reported as `khat` / `khat_status` / `khat_warnings` on the fit, on every RCA and what-if node, over MCP with a `how_to_read` entry, and in the UI. `fit_quality` stays two-valued and goes `suspect` when either check fails; an uncomputable k̂ is withheld under `unavailable` rather than zeroed (rule 3). **Then the item's own "or" resolved the other way.** The first cut escalated: `run_rca` and `run_scenario` re-fitted an `unusable` node with NUTS, capped at four per analysis. Measurement killed it — k̂ rejects *essentially every real node*, so escalation was the common path rather than a rescue, and the speed it was protecting turned out not to exist (below). So **NUTS became the default on every path that fits on the caller's behalf** — `run_rca`, `run_scenario`, `POST /analyze/{name}` — and ADVI became an explicit `?inference_method=advi` opt-in, now available on all three routes with one vocabulary and one default. Escalation was deleted outright (`MAX_ESCALATIONS`, `escalate_on_khat`, `escalation_budget_warning`, the `escalated` status, the UI badge): on the default path there is nothing to escalate, and on the opt-in path escalating spends 2–20× the cost the caller explicitly declined. k̂ is now a disclosure, not a trigger. Reuse is capped in the other direction instead: `cached_fit_is_usable`, imported by both orchestrators, lets a cached NUTS fit answer an `advi` request but never the reverse, so one viewer's triage run cannot decide the sampler behind another's default analysis

**Why:** Today's `fit_quality` for ADVI checked only that the ELBO stopped moving, so a well-converged *bad* approximation passed as `"ok"`. **The measurement is worse than the item assumed, and that is the finding.** k̂ flags mean-field on *every* probabilistic node of the White Cube tree at full window — k̂ 10.18 / 1.07 / 0.85 / 1.36 at `random_seed=0`, including the two the ELBO check passed — and on the bundled jaffle tree's `order_count` (1.04). The cause is this engine's own geometry, not the diagnostic: one latent trend state per fitted period, strongly correlated between neighbours, is exactly what a factorized Gaussian cannot represent. It is not a dimensionality artifact — the same code returns k̂ = 0.31 on a 30-dimensional posterior mean-field *can* represent, 0.95 on Neal's funnel, and 4.1 on a two-collinear-parent ridge. **And the cost argument collapsed.** The 106-metric B2B reference tree contains exactly **five probabilistic fits** (47 formula nodes, 54 leaves); fitting all five over the full window at `draws=500` measured **ADVI 31.3s vs NUTS 28.0s** — the exact sampler was the *faster* of the two, on four of the five nodes, and ADVI flagged **all five `suspect`** where NUTS returned **four of five `ok`**. The approximation does still save time on the shorter windows an RCA fits (`total_mrr` over its ancestors: 10.4s vs 19.4s), but that is tens of seconds against every published coefficient on the tree. **What exactness buys, measured across all four demo stories** (ADVI → NUTS, cold cache, `random_seed=0`): story A `sessions ← marketing_spend` **−108.2 → −68.8** (0.678 → 0.431 of the gap); story B **178.1 → 114.0** (1.093 → 0.700); story C **88.4 → 62.7** (1.426 → 1.011); story D **202.0 → 129.0** (0.864 → 0.552). **And it is not a one-directional shrink, which is the part that makes it dangerous.** Story B's `customer_churn_rate ← member_activity_rate` moves the other way — −0.049 to −0.077 of the gap, 57% *larger*. **On that same edge the coefficient's own 95% HDI changes verdict**: mean-field reported β = −0.0233, HDI [−0.053, **+0.005**], straddling zero; NUTS reports −0.0361, [−0.059, **−0.013**], clear of it — *under*-confident about a real effect, the opposite of the charge usually laid against mean-field, and the direction that would have quietly weakened the demo's own claim that the tree recovers a planted edge. What is consistent is the trend delta, which mean-field collapses toward zero every time (A +1.2 → −12.7, B −7.3 → +8.0, C +0.6 → −11.2, D +5.7 → +69.1); β then absorbs the error in whichever direction the ridge runs, so the sign of the bias is not predictable from the payload. **A passing k̂ bounds the error but does not zero it**, which is worth knowing: story D's `trial_conversion_rate` is the one demo node mean-field genuinely represents (k̂ **0.497**, `ok`), and its activation share still moved **70.7% → 68.0%**. **And the interval verdict can flip the other way too**: story B's `trial_conversion_rate ← trial_days_active` interval *excluded* zero under ADVI ([3.1e−5, 0.0084], P(dir) 0.98) and straddles it under NUTS ([−0.00035, 0.0104], 0.949). Two edges, two directions, no rule a reader could apply. **What it costs:** the four demo RCAs go 10.9 → 42.3s, 8.2 → 46.2s, 2.2 → 9.8s and 5.9 → 24.1s. `tests/test_white_cube_demo.py` runs **175s**, *down* from the 225s the escalating version took — an escalated node paid for both fits. The k̂ computation itself is cheap — ~0.2s after a one-off ~1.5s graph compile. Three things this does **not** close: k̂ is a verdict on the *joint* posterior, so it cannot say how wrong any single marginal is; a `suspect` (0.5–0.7) node on the opt-in path is still published from its approximation with only a warning; and k̂ was itself a Monte-Carlo estimate reported without its own error — see [S22](#statistical-rigor-s--a-standing-workstream), whose stakes this change lowered and which closed it on 2026-08-27


## S3

**Status at compression:** ✅

**Posterior predictive checks on every fit** — simulate replicated series from the posterior, compare summary statistics against the observed series, flag nodes whose data sits in the tail; surface through the existing `fit_quality` channel. **Shipped 2026-08-29.** `_ppc_diagnostic` scores four statistics per fit — `min`, `max`, `resid_max`, `resid_acf1` — as two-sided mid-p posterior predictive p-values in two bands (`moderate` p < 0.10, `severe` p < 0.02, wider than convention because four statistics cross a 0.05 bar 19% of the time by chance), on the fit, every RCA node, every what-if node, over MCP with a `how_to_read` entry and on `explain_metric`, and in the UI. `severe` moves `fit_quality` to `suspect` (`_ppc_moves_fit_quality`) — the roadmap's `fit_quality` ask, honored for the strong band only — and on a NUTS fit is the only thing that can, so `suspect` there now means *the model is wrong*, not *the sampler struggled*

**Why:** The single most informative Bayesian model check there is (Gelman et al., 2020) and the one the engine most conspicuously lacked. A badly misspecified node used to pass silently as long as it converged. **The measurement rewrote one design choice:** the obvious statistic, the series' standard deviation, is *vacuous* here — `y` is z-scored and `sigma_obs` is free, so replicated spread matches observed by construction (p = 0.479 / 0.499 / 0.521 across a well-specified, a t(3) and a Poisson world). It is deliberately absent and a test pins the absence. On the real trees the check separates cleanly rather than spraying: five of six probabilistic nodes `ok` with p-values 0.30–0.96, one `moderate`


## S6

**Status at compression:** ○

**Data-driven bootstrap block length** (Politis & White, 2004), replacing the fixed per-grain constants in `BOOT_BLOCK`. **Promoted and re-scoped 2026-08-13 by [C4](#horizon-0--correctness-numbers-the-engine-cant-defend)'s measurements**, which were taken to justify the block *cap* and incidentally measured the block *value*. Two findings this item now owns. **(a) `BOOT_BLOCK["day"] = 7` resonates with a weekly cycle.** A 7-day block contains each weekday exactly once, so a weekly seasonal component cancels *identically* in every replicate. Sweeping the block on the bundled demo tree, the published `average_order_value` interval width runs b=1 → 768, b=2 → 1037, b=3 → 1028, b=5 → 747, **b=7 → 299**, b=13 → 285: the shipped default is a **local minimum** of the honest width, not a plateau. It repeats at 28-day windows (b=7 → 503 vs b=3 → 860). No cap can fix it — the cap chooses *how far down* from the constant, and the constant is the problem — so every daily-grain interval on a weekday-seasonal metric has been optimistic by roughly a factor of three, and is disclosed as such in [`docs/model.md`](../docs/model.md) until this lands. **(b) Under serial dependence, short windows are weakly informative whatever the block** — 0.17–0.61 of the true sampling variance across every block length tried on an AR(1) at ρ=0.6. That part is inherent to the window rather than to the estimator, so it is a disclosure, not a defect, and it is why C4 closing does **not** fully retire the "treat a short-window CI as a lower bound" advice

**Why:** Block length currently is not estimated from the data at all. Too short understates uncertainty, too long overstates it — and the current values were reasonable guesses, which is now measured rather than suspected: the daily constant is the single worst choice in its neighbourhood on exactly the seasonal daily data the engine is most often pointed at


## S10

**Status at compression:** ✅

**Posterior predictive plot in the UI** — observed vs replicated series per node. **Shipped 2026-08-30.** The Metric tab gains a *Posterior predictive check* panel: the fitted series against the 50% and 95% quantile bands of the replicates S3 already draws, the median replicate, and the periods the 95% band misses. Persisted as `FitResult.ppc_band` and served by `GET /metrics/{name}/ppc`

**Why:** The most persuasive single visual a Bayesian tool can offer, and nearly free once S3 computes it. **"Nearly free" was wrong, and that was the item's first real decision.** S3 builds its `(500 x n_periods)` replicate array inside the `pm.Model()` context and *discards* it — deliberately, under rule 2, because on White Cube's `trials_started` at the full window that array is 3.16 MB and its `mu` another 3.16 MB, on every fit, in a cache budgeted in gigabytes. What survives in `diagnostics["ppc"]` is four p-values, ~600 bytes, with no per-period series anywhere. So S10 had to choose what to persist. It persists **five quantiles plus the observed series**, computed while the draws are still in scope: 31.6 kB as numpy, 160 kB as the Python lists that ride on the fit, 88 kB as JSON — 0.6% of the 24.6 MB trace beside it, and `_trace_nbytes` counts it rather than trusting that ratio. Recomputing behind a route was rejected outright: `sample_posterior_predictive` needs the model *graph*, so a route would refit the node — a minute of NUTS to redraw a chart, against a second posterior that is not the one the published p-values came from. It lives on `FitResult` and behind its own route rather than in `diagnostics`, because that dict is copied whole onto `GET /metrics/{name}` and its `ppc` block onto every RCA node and every MCP payload — 88 kB x 106 nodes of chart data handed to an agent that cannot see a chart. **The rendering pass found two defects the payload could not have.** Plotly's default SI exponent format labels a formula node's identity residual of 4.5e-13 as `400f`, which reads as four hundred of something rather than as machine epsilon; and a five-entry Plotly legend in a 360 px sidebar wraps to five rows and draws them *inside* the plot, over the densest part of the series. Both fixed — powers of ten on the axis, `fmt()` on every hover number, and an HTML key under the chart in `.win-ref`'s existing idiom. Nothing is tinted by verdict: on `trials_started` the 95% band visibly crosses zero on a count floored at 6, and the geometry is the evidence


## S15

**Status at compression:** ○

**Multiplicity and selection-aware reporting** — disclose first (`how_to_read`, [`docs/model.md`](../docs/model.md), the UI), then evaluate whether the reported interval on the *selected* top cause can be made selection-aware

**Why:** A single `run_rca` on a 15-node tree emits 25–30 intervals plus a `prob_same_direction` each, sorts by effect size, and presents the top one — whose `ci_95` was computed **pre-selection**. Under a global null ~1.5 of those intervals exclude zero by construction, and the window pair is a free user choice with no cost to retrying. The README's own essay makes this argument against unconstrained agent search; we have a bounded version of the same problem and disclose it nowhere. *Considered and not chosen as the fix: hierarchical pooling of `beta_raw` across a node's parents. Parents are heterogeneous quantities in different units — pooling them toward a common mean has no substantive justification, and the independent `Normal(0,1)` on the **rescaled** coefficient is deliberate. Disclosure is the MVP; pooling stays an option to argue for, not a plan*


## S16

**Status at compression:** ○

**Forward-simulation variance in the trend interval** — `rca.py:1618` computes `trend_delta` from `trend_samples[:, -1]`; `t_an` is computed three lines earlier and feeds only the seasonal term, so a one-day analysis window and a ninety-day one starting the same date return the **identical** trend estimate *and* the identical CI. Add the omitted forward-simulation variance so the interval grows with the horizon

**Why:** The flat *point* forecast is a deliberate, documented property of a local-level random walk (and S8/3.4 address it). The horizon-invariant *interval* is a distinct and more mechanical defect: the random walk's forward variance accumulates with each step past the fit end and is simply absent. **Measure the magnitude before quoting one** — it scales with `σ_trend`, which this model prioritizes tightly, so the size of the understatement is an open empirical question and the current external estimate is asserted rather than measured. `components.trend` is the number that gets narrated


## S17

**Status at compression:** ○

**Rebuild the calibration suite's coverage test** — draw truth from the DGP rather than the realized series; add the two cases with **zero** coverage today; vary the seed per world; raise the pass bar

**Why:** `_planted_step_world` computes `truth = beta * (x[an].mean() − x[ref].mean())` from the **realized** `x`, and checks it against percentiles of `beta_samples × bootstrap of that same realized x` — so the window-sampling term is pure added width around a point already equal to the truth's x-factor, and the inflation is precisely what would hide a narrow ADVI posterior. Layered on: an 80% bar for a nominal 95% interval has no power to reject true coverage of 0.85, all 20 worlds share one DGP varying only the noise seed, and `random_seed=0` is fixed across them. Two things are consequently untested anywhere — **formula-node CIs**, which come 100% from C4's bootstrap, and **collinear parents** (S4's failure). The design of 1.2 is right; this implementation cannot fail. Cheap complement to S5, not a replacement. **Note (2026-08-08):** the collinear case used to be borrowable from the reference tree; [C10](#horizon-0--correctness-numbers-the-engine-cant-defend) fixed it there, so this item now owns building the fixture


## S18

**Status at compression:** ○

**Right-censored metrics — series whose past values restate.** The snapshot key is `(metric, grain, kind, window)` (`snapshots.py:_filename`) with no content hash and no TTL, so a series that rewrites its own history is frozen at whatever it said on first fetch, and a model refit from snapshots trains on values the warehouse has since changed. Options, cheapest first: content-hash or bitemporal snapshot invalidation; a declared `settlement_lag` on a node, so RCA refuses to target periods still inside it; or a settlement-lag edge type relating a booked basis to its settled one

**Why:** Found at Northern Nights (2026-08-11), where payment plans settle backwards and the settled basis catches ~25% of booked early in a cycle — but the shape is general: late-arriving conversions, refunds, chargebacks, insurance claims, anything bitemporal. The engine has no way to say a number is provisional, so the honest workaround is entirely the author's discipline (fit a never-restating booked basis; keep settled as a reporting leaf, never an in-cycle RCA target). That discipline is now documented in [docs/deploying.md](../docs/deploying.md#snapshots-fetch-once-refit-forever), which makes it a *disclosed* limitation rather than a silent one — the S-item bar, not a reason to close it


## S19

**Status at compression:** ○

**Partial pooling across a repeated-cycle grouping** — let nodes declare membership in a `cycle` (edition, season, cohort, campaign) and partially pool coefficients across cycles, so a node with five observations borrows strength from its own history rather than fitting each cycle alone

**Why:** The thin-panel case: one product cycle a year and five editions of history ever is not a pathology, it is festivals, conferences, annual enrollment, agriculture and elections. **Deliberately not a reopening of [S15](#statistical-rigor-s--a-standing-workstream)'s rejected pooling**, and the distinction is the whole argument: S15 declined to pool `beta_raw` *across a node's parents*, because parents are heterogeneous quantities in different units with no substantive reason to share a mean. Pooling one node's *own* coefficient across repeated instances of the same cycle has exactly the justification S15 found missing — the instances are the same quantity measured again. Raised by Northern Nights (2026-08-11)


## S8

**Status:** ✅ shipped 2026-11-24

**Local linear trend as an opt-in.** A node declares `trend: {kind: local_linear}`, and the trend gets a slope state beside the level: `trend[t] = trend[t−1] + slope[t−1] + η[t]`, `slope[t] = slope[t−1] + ζ[t]`, with `σ_slope ~ HalfNormal(0.001)` by default (`trend.slope_sigma`; `0` means a fixed drift). Level and slope are both integrated out in the Kalman filter that S25 built for the level, and recovered per draw with a simulation smoother (Durbin & Koopman) rather than forward-filtering backward-sampling, whose 2×2 prediction covariance is singular under fixed drift and at the first periods of a draw with a tiny `σ_trend`. The ADVI opt-in carries the slope as an explicit, non-centered latent, like the level. A node with a non-Gaussian `likelihood` (S20) keeps the explicit latent for both states. The local level stays the default.

*Measured* on White Cube's null calibration ([`innovation_rca_design.md`](innovation_rca_design.md) §6.2: 32 clean weekly windows per node, 7- and 28-day horizons, level against the default slope, a fixed drift and a looser slope):

- **The growing stock is fixed.** `active_subscriptions`' mean `z` went from 1.31 to 0.20 at 7 days and from 2.25 to 0.02 at 28, and its predictive interval got four times narrower, because the level no longer has to absorb growth as noise.
- **Parentless flows lose a third to a half of their upward bias**, not all of it (every one still positive). A looser slope takes off more on five of six.
- **Fixed drift is worse than the default** on the stock (1.43 at 28 days), since one constant slope lags the recent one.
- **The slope is wrong on rates.** `customer_churn_rate` went from 0.10 to −0.31 at 7 days and from 0.36 to −0.69 at 28: past drift is extrapolated into a window where it does not continue.
- **Learned coefficients barely move** (no interval that excluded zero stopped doing so), and **every planted root still scores**; a slope costs the ramp a little evidence at 28 days and does not hide it.
- **Cost:** two to three times the fit time (about 3 s → 7.5 s on a week-grain node, 10 s → 29 s on day-grain `sessions`).

*What that decided.* Opt-in, not a default and not a role rule. A rule of "slope on parentless flows and stocks" was measured too (§6.3, together with S20's likelihoods): the slope moves the bias, the likelihood moves the spread, and the two add. One tree is not enough to change every user's default, so that decision stays open. The identifiability worry (a slope crediting itself with growth a parent would otherwise explain) had only a weak test, since this tree has no week-grain child of a smoothly growing parent; `docs/model.md` limitation 3 carries the caution.

**Why:** A node with genuine momentum was modeled as a level that happened to move, which pushed momentum onto the parents and biased the "versus expected" forecast upward on every growing source metric.


## S20

**Status at compression:** ○

**Zero-inflated and count likelihoods** — the observation model is Gaussian throughout (`model.py:727`). **Sharpened 2026-08-17, and split into a cheap half and the real one:** the misspecification is currently *undisclosed* — a mostly-zero series fits, converges, and stamps `fit_quality: "ok"` (the ELBO check says only that the optimizer stopped, per [S2](#statistical-rigor-s--a-standing-workstream)) with nothing in the payload or the docs saying otherwise, which fails the S-track's own disclosed-limitation bar for the one client whose business is built of long true-zero windows. **The disclosure half shipped 2026-08-17**: when ≥25% of a node's fitted periods are exactly zero, the fit emits `likelihood_warnings` (a channel parallel to `seasonality_warnings` — not a `fit_quality` downgrade, which would conflate convergence with misspecification and put the wrong explanation under the UI's *suspect fit* text), carried on the RCA payload, rendered in the live node detail and the export's caveat block, kept by `compact_rca` with an `RCA_HOW_TO_READ` clause, and written up as limitation #7 in `docs/model.md`. Detection keys on *exact* zeros (the flow zero-fill contract writes literal 0.0; near-zero is a different regime) over the raw pre-normalization series. The likelihood itself stays scheduled here, and closing it deletes the disclosure. Offer a small, named set of alternatives (Poisson/negative-binomial for counts, a zero-inflated variant for spiky series with structural zeros), declared per node like `kind`, rather than a general likelihood language

**Why:** A seasonal business has months-long true-zero windows between cycles, and a Gaussian fit to a series that is exactly zero for a third of its length puts mass on negative counts and mis-states the variance everywhere else. Distinct from [C4](#horizon-0--correctness-numbers-the-engine-cant-defend), which the same series also triggers: C4 is a degenerate *bootstrap* over a constant window, this is a misspecified *likelihood*. Fixing either alone leaves the other. Raised by Northern Nights (2026-08-11); MVP-first discipline applies — a named few, not a modeling language

**2026-11-17, first half built; status unchanged (○).** A per-node `likelihood` (`gaussian` default, `negative_binomial`, `mean_scaled_gaussian`) on an identity link, so `beta_raw` and the trend and seasonal components stay additive and `rca.py` / `simulate.py` are untouched. A non-Gaussian node keeps the explicit latent level and says so (`diagnostics["level"]`).

*Diagnosis first* (Gaussian residuals on the seven White Cube flows the null run in `innovation_rca_design.md` §6.1 found over-confident): not heavy tails and not zeros. The fitted level grew 2 to 11 times over the fit history (top tercile against bottom) and the residual sd grew with it, so one `sigma_obs` is 1.2 to 1.5 times too narrow in the last third of the window. Scaling residuals by sqrt(level) evens the sd across the window on six of seven and takes the excess kurtosis from 1.1-3.0 to 0.1-1.0 on the five of those that had any (`trials_started` had none); `marketing_spend` wants the level itself (variance power 2.1). A Student-t was not built. `trials_started` is binomial thinning of `signups` (residual variance 0.52 of the mean), under a Poisson, so a negative binomial is the wrong family for it: fitted anyway as a check, its PPC was `severe` in 31 of 32 windows.

*Measured* (32 clean weekly windows, 7-day horizon, sd of z about the node's own mean so the forecast bias S8 owns is kept apart; Gaussian then the declared likelihood):

| Node | Likelihood | sd z | PPC `ok` windows | Median fit |
|---|---|---|---|---|
| `reactivations` | negative binomial | 1.56 to 0.94 | 6 to 32 | 2.6s to 11.1s |
| `direct_conversions` | negative binomial | 1.54 to 1.12 | 0 to 30 | 2.7s to 10.7s |
| `sessions` | negative binomial | 1.17 to 1.05 | 30 to 31 | 9.5s to 51s |
| `trials_started` | mean-scaled Gaussian | 1.19 to 1.03 | 0 to 29 | 7.5s to 14.1s |
| `expansion_mrr` | mean-scaled Gaussian | 1.26 to 0.96 | 0 to 0 (`min`: zeros) | 2.8s to 9.0s |
| `marketing_spend` | mean-scaled Gaussian | 1.36 to 1.31 | 0 to 0 | 5.5s to 30s |
| `contraction_mrr` | mean-scaled Gaussian | 1.86 to 2.87 | 0 to 0 | 2.9s to 10.8s |

Mean z does not move (0.34 to 1.00 on the six positive ones), so `|z| > 2` on the five nodes that improved falls only from 15.0% to 10.7%, and from 10.6% to 6.3% once each node's mean is removed. Fit times were taken on a heavily loaded machine; read the ratios, about 4 to 5 times.

*What that decided.* `mean_scaled_gaussian` is refused on a series that is exactly zero in half or more of its fitted periods: `contraction_mrr` got worse there (sd 3.1 against 1.8 in those 24 windows) because a variance that shrinks with the mean pulls the level onto the zeros.

*Still open, which is why the row is:* the zero-inflated variant the row names (no White Cube series has structural zeros to diagnose one against; a planted off-season fitted with the plain negative binomial did pass its PPC); currency that is zero half the time (`contraction_mrr`, a compound Poisson, wants a Tweedie-type likelihood); noise proportional to the level (`marketing_spend`); the RCA payload, MCP shaping and UI do not name a node's likelihood; `likelihood_warnings` and limitation 7 stay because the default is still Gaussian; the explicit latent's cost (numba measured 1.4-1.5x faster for it and is not adopted yet); and no demo tree declares a likelihood.


## S21

**Status at compression:** ○ · **Closed:** ✅ 2026-11-24 (account below)

**Fit a node with undefined periods by masking the likelihood, not refusing it** — **optional; build it when a real tree needs it, not before.** [1.11](#horizon-1--prove-it-a-trustworthy-reproducible-rca) settled the undefined-rate policies and chose *refusal* at the fit: a node with any undefined period reports `fit_failed`, naming the periods. The argument for that choice is sound and worth keeping — imputing fabricates an observation, and dropping the row re-dates every later period, which is the defect roadmap 1.1's gap-free spine check exists to prevent. But there is a third option it does not take. **Missing observations are the case a state-space model is built for**: the latent trend keeps a state at every `t` and the likelihood is simply not conditioned on the periods that have no value — mechanically `pm.Normal(..., mu=mu[mask], observed=y[mask])`, with the trend, seasonality and regressors untouched. The node keeps its posterior instead of losing it, and the uncertainty at an unobserved period widens on its own, which is the honest answer rather than a stated one. **Why it is optional rather than scheduled:** the refusal degrades gracefully today — `fit_failed` reports the node's own gap and the other 17 of 19 nodes in scope still answer — so nothing is *wrong*, only unavailable, which is the S-track bar rather than the C-track one. It costs a real posterior only on nodes that are both probabilistic *and* have undefined periods, and no shipped tree has one: White Cube's `churn_arpu` is a rate with no probabilistic parents. The trigger to build it is a client tree where a fitted node has genuine gaps — a quiet flow denominator on a learned edge — at which point the node is silently unavailable rather than merely refused. Two things to settle first if it is taken up: whether `fit_quality` must carry the observed-period count (a fit on 60 of 100 periods is not a fit on 100), and whether `MIN_FIT_PERIODS` counts observed periods or spine periods — it should be observed, or the floor is not the floor

**Why:** The alternative to a posterior is no posterior, and this project's own position is that withholding is honest — so this is not a correctness gap and does not belong in Horizon 0. It is here because the *capability* is one the model already has and is not using: a Kalman-style latent trend handles a missing observation natively, and refusing the whole fit over one dark week spends a node's entire posterior to avoid a problem the model structure solves. Cheap to try (the mask is a few lines), easy to measure against the refusal on the same tree, and reversible

**Shipped 2026-11-24.** The trigger the row named arrived: fake_companies'
Meridian (B2B) tree has `sales_cycle_days`, the mean cycle of the deals closed
that week, which has no value in a week with no closes. The tree was re-wired
so no fitted node depends on it, and this was built against synthetic worlds
of the same shape.

*The mechanism.* An undefined period is a missing observation. The row stays,
nothing is imputed, and the likelihood skips it. Under NUTS (S25's marginalized
path) both Kalman filters, the local level and S8's local linear trend, predict
without updating at an unobserved period. The gain is zero, the level carries
forward, its variance grows, and the period adds nothing to the
log-likelihood. That is the exact marginal likelihood of the observed periods,
and `tests/test_undefined_periods.py` checks it against the dense Gaussian with
those rows removed, for both filters, with leading and trailing dark runs. The
state draws use the missing-observation recursions: FFBS keeps the predicted
moments as the filtered ones, and the Durbin–Koopman simulation smoother sets
the innovation to zero and `rho <- T' rho`. Both are checked against the dense
conditional. Under ADVI and S20's declared likelihoods the explicit latent's
likelihood is indexed to the observed periods (`mu[obs]`, `y[obs]`). The two
computations agree within four Monte-Carlo standard errors on every sampled
parameter and on the level at an observed period, inside a dark run and at an
unobserved last period. That holds for both trend kinds, on a world with gaps
in the target and in the parent. A fit with nothing unobserved runs exactly
the pre-S21 graph (`mask = None`).

*The two questions the row set.* `MIN_FIT_PERIODS` counts observed periods
(`_enforce_fit_length(..., n_unobserved=)`), and the refusal says how many
periods had no value. The observed count rides every fit as
`diagnostics.n_observed` and `n_periods`, and every `fit_window` (RCA node,
`GET /metrics/{name}`, MCP `explain_metric`) as `n_observed`. When anything
was skipped there is also an `unobserved` block (count, share, `by_series`,
the first 20 dates) and an `unobserved_warnings` sentence. MCP adds
`fit_observed_periods` and a per-node `how_to_read` line only when the count
differs. The UI prints "fitted on 84 observed of 110 weeks" on the RCA node,
the export and the Metric tab, and the PPC chart draws gaps. It does **not**
move `fit_quality`. A fit through dark periods is a correct fit that is
honestly less sure there, which is the argument collinearity already made.

*Three judgements the row did not settle.* **Parents.** A parent undefined at
a period, read at its lag, makes the child's period unobserved too. The
regression `y = … + βx` has no value where `x` has none. Refusing would cost
the child its posterior for a gap in another series, and filling `x` would
invent a regressor value (rule 1). `by_series` names whose gap each was. The
attribution windows still refuse an undefined parent period (C29): the fit runs
through the gap, but `β × Δparent` over a window has no value there. **A cap
at half.** On a planted world (120 daily periods, 12 seeds per share, NUTS),
with undefined periods placed at random and, separately, concentrated where
the level was low, the coefficient's 95% interval covered the planted value in
10–11 of 12 fits at every share from 0% to 60% (10 of 12 fully observed). It
showed no bias beyond 0.02, and its width grew from 0.28 to 0.35. At 75% it
covered 10 and 9 of 12, width 0.41, with divergences rising. So the posterior
stays honest past the line, and the cap is not statistical. It is where the
question changes: most of the level is interpolated, the RCA trend delta reads
it, and a series undefined in most periods at its grain is a sparser series
than that grain. The refusal names a coarser grain as the remedy, and the
number matches `_MEAN_SCALED_MAX_ZERO_SHARE`'s reasoning. **Infinity.** `±inf`
is refused by name rather than treated as undefined. It is a value the source
computed wrongly, and masking it would pass a defect off as a fact.

*Measured.* On the planted weekly world (110 weeks, closes ~ Poisson(1.4), 26
weeks with none), `sales_cycle_days` regressed on `deal_size` came back
β = 0.85 [0.72, 1.00] against a planted 0.8, 0 divergences, R̂ 1.01, PPC ok, in
5.8s. Before S21 that node was `fit_failed`. Its child `bookings`, whose own
series is complete, was refused too, because its parent was undefined. It now
fits on the same 84 weeks (β = −1.99 [−2.14, −1.84] against −2.0) and names
`sales_cycle_days` as the source of its 26 unobserved weeks.

*What it leaves.* The PPC's `resid_acf1` pairs neighbouring *observed*
periods, which can straddle a gap. The replicates are scored the same way, so
it stays a valid check of a slightly different statistic, and
`docs/model.md` says so. A rate node's trend component averages the level over
all of a window's periods while its baseline is `Σnum/Σden` over the defined
ones. That is a small mismatch on a mostly-dark window, and it is documented
rather than changed.


## S22

**Status at compression:** ✅

**k̂ is a Monte-Carlo estimate published without its own error** — [S2](#statistical-rigor-s--a-standing-workstream) computes k̂ from `_KHAT_DRAWS = 1000` samples of the approximation, and `POST /analyze/{name}` does not seed that draw. So the diagnostic that decides whether a node's intervals are evidence is *itself* an estimate with sampling error, reported as a bare number. Measured 2026-08-22 on the White Cube tree at full window, two consecutive unseeded calls: `customer_churn_rate` **1.23** then **0.79**, `trials_started` **0.89** then **0.77**, `sessions` 11.20 then 11.22. The verdict was `unusable` every time, so nothing published was wrong — but the spread straddles the 0.7 band edge on both of the borderline nodes, and a node whose true k̂ sits near 0.7 will read `unusable` on one call and `suspect` on the next — two different verdicts about whether the same intervals are evidence. **Lower stakes since 2026-08-24**, when the default moved to NUTS and k̂ stopped gating an escalation: it is now a disclosure on a path the caller chose, not a decision the engine makes. Two fixes, and they are independent: (a) **seed it** — `fit_metric(random_seed=…)` already threads through to `_psis_khat`, but the `/analyze` route passes nothing, so the same request twice can give two answers about the same fit, which is not a property a diagnostic may have; (b) **report the error** — k̂'s Monte-Carlo standard error is computable from the same PSIS fit, and a band edge crossed by less than that error should say so rather than picking a side. Scope note: the RCA and what-if paths already seed (`random_seed=0`), so a k̂ quoted from an `?inference_method=advi` analysis there is reproducible; this is the manual-fit path and any figure quoted from it, including the ones this repo's own docs quote. **Shipped and closed 2026-08-27.** Two independent fixes, and the row's own (a)/(b). **(a)** All three paths that fit on a caller's behalf now read one `FIT_RANDOM_SEED` (defined beside the four sampler budgets in `engine/model.py`, for the same reason), and `test_every_fit_the_engine_runs_for_a_caller_is_seeded` AST-walks the package — direct calls and `asyncio.to_thread(fit_metric, ...)` alike — for one that does not pass it, so the fourth call site cannot repeat the defect. `fit_metric`'s own default stays `None`: a library caller may want an unseeded fit, a server may not answer one question two ways. Re-measured immediately before the fix, the spread was **worse** than 2026-08-22's: `customer_churn_rate` **1.23 then 1.91**, `trials_started` **0.94 then 1.19**, `sessions` 11.73 then 10.20. After it, two consecutive calls are identical on all four learned nodes, and the figures `docs/model.md` and the white paper quote reproduce **exactly** from the documented route — **10.1769 / 1.0720 / 0.8542 / 1.3564** for `sessions` / `trials_started` / `trial_conversion_rate` / `customer_churn_rate`. **(b)** `khat_se` is the generalized Pareto shape parameter's asymptotic standard error over the M points ArviZ actually fits (Smith 1985; Hosking & Wallis 1987), scaled by `M / (M + 10)` for the shrinkage in that estimator's own prior, with M recomputed from ArviZ's cut rather than assumed — 1000 draws give **95** tail points, not the ~200 the code comment claimed. Validated against what it describes: holding one approximation fixed and re-estimating k̂ over 60 independent draws, published-SE ÷ empirical-SD came out **1.06 / 1.11 / 0.90 / 1.04** on four posteriors spanning k̂ 0.03–1.15. **The size of the error is the finding:** ~0.15 near the 0.5 bar and ~0.2 near k̂ = 1, against a `suspect` band 0.2 wide — so that band is frequently not resolvable at 1000 draws, and `trial_conversion_rate` on the demo tree is a live case at **0.854 ± 0.172**, `unusable` on the point estimate and unable to separate `unusable` from `suspect`. The expression: `khat_status` **keeps** meaning which band the point estimate is in (no consumer reinterprets it, and the UI's "k̂ is above 0.5" tooltips stay true), and a new `khat_borderline` flag carries the separate claim that the band is not resolved — with the estimate and its error inside the one `khat_warnings` sentence rather than a second entry, since every surface renders that list verbatim. `fit_quality` follows the flag, **including from an `ok` k̂**: the gate asks whether a fit can be trusted as-is, and "not shown to be far from the posterior" does not answer it. Shrinking the error instead was costed and rejected — the tail grows as √n, so halving it needs 16× the draws. `khat_se` is `None`, never `0.0`, where the asymptotics do not hold (rule 3, one field over from where S2 applied it); `khatNote()` in the UI now takes the node rather than the bare status, because a borderline `ok` would otherwise render nothing at all

**Why:** Rule 1's shape, one layer in from the provider boundary: the check that exists to refuse an approximation is approximating, and says so nowhere. It is not a correctness defect — the bands are wide relative to the noise for the nodes that matter, and the published verdicts held across every run measured — which is why it is S-track rather than C-track. But this project's argument for k̂ is that a number without a stated uncertainty is not evidence, and k̂ was exactly that number. Found while re-measuring S2 against #88's regenerated demo data, when two runs of the same script disagreed


## S23

**Status at compression:** ○ · **Closed:** ✅ 2026-09-14 (account below)

**Reference-window sensitivity** — every number the engine publishes is a contrast of two window means, and the only uncertainty ever quantified is *within*-window sampling; nothing resamples the choice of window, and that choice is usually the engine's own (`default_reference_window` applies four heuristics in sequence, none a property of the data). Everything downstream moves with it — `baseline`, `gap`, `share_of_gap`, `localized`, and the entire `ranked_causes` ordering — and the payload's only signal is `reference_defaulted: true`. Recompute the target's gap and the top-ranked cause under two or three neighbouring reference blocks and publish the spread; minimally, a named caveat beside `reference_defaulted` the way `unexplained_status` and `window_aggregate_reason` are named. From the [2026-08-29 grill](grill_2026_08_29.md)'s "weakest load-bearing assumption"; rationale in whitepaper §4.2

**Why:** The module scrupulous enough to censor a direction probability at 1 − 1/500 says nothing about the single input with the largest influence on its headline answer — a reader cannot tell whether "X is the top cause" survives moving the reference window by one week

**Shipped 2026-09-14.** The MVP the row named, and no more: two neighbouring
reference blocks, not a resampling scheme. `run_rca` ends by re-running its own
attribution — same analysis window, same cached fits, no new sampling — under
the published block shifted back one period (seven days; a calendar month when
the scope's coarsest grain is month) and back one whole block length, each
clamped to `_earliest_readable_reference` (the floor the default already
respects) and reported as unavailable, with the reason, when no readable
history remains. The verdict is `reference_sensitivity.status`: `stable` when
every alternative that could answer names the same first-ranked cause and the
same gap direction (direction judged at the node's scale, C5's epsilon);
`unstable` when either differs, with `top_cause_stable` / `gap_sign_stable`
saying which and each alternative carrying what it became; `unavailable` when
none could answer — and every surface renders that third state as *unchecked*,
never as fine. `gap_range` spans the published gap and the answered
alternatives and is a sensitivity band by name on all three surfaces
(`docs/model.md`, `RCA_HOW_TO_READ`, `REFERENCE_SENSITIVITY_NOTE`), kept out
of `ci_95` because window choice is not sampling error.

Three judgments the row did not settle. **It runs on a chosen reference too**,
not only a defaulted one: a chosen block is one choice among neighbours just
as the engine's is, and the reader's question is the same. **The rule-3 path
catches the engine's own refusals**: an alternative block the engine would
422 on — coverage, an undefined rate target over that block, no whole period —
is caught as `ValueError` and becomes that alternative's `reason`, verbatim,
rather than failing the analysis or being silently skipped; a non-finite gap
is withheld as `gap_unavailable`. **No new progress stage**: the alternatives
are the attribution again, so `attributing` stays literally true of them (one
rotating phrase was added). Cost is bounded by the count of shifts, measured
on the demo tree in the PR; the O(2ⁿ) Shapley games it re-runs are capped one
level down (rule 4).

Tests are formula-only worlds in `tests/test_reference_sensitivity.py`, in the
fast loop: a planted step whose verdict is `stable`; a prior `aov` bump placed
exactly over the block one earlier, so that reference flips both the gap's
sign and the top cause to `aov`; an analysis at the data start where no
alternative fits (`unavailable`, not `stable`); a block shortened to the
loaded history saying so; a rate target undefined over one alternative,
withheld and still encoding strictly.


## S24

**Status at compression:** ○ (designed 2026-09-14) · **Closed:** ✅ 2026-09-21 (account below)

**Known, dated interventions — a declared step/pulse term in the fit** — a node declares `interventions:` (name, date, `kind: step|pulse`, optional business-unit prior), each a known 0/1 regressor on its own `beta_intervention` axis (never appended to `beta`, whose order is the parent list), learned by default from instances inside the fit window and dropped by name when there are none; an explicit per-intervention `learn_from: window` opt-in lets the fit see the event's own periods (Box–Tiao intervention analysis) with the claim stated on the payload, and a per-node `fit_start` beside it. Design: [step_change_design.md](step_change_design.md).

**Why:** Raised by issue #114 (a ticketed-event tree: price flips, on-sale and announce days are steps, and a local level cannot take a step, so the S3 check says `severe` and the practitioner has nowhere to go inside the tool) and independently by a marketing team the same day (a campaign flag that lives only in the analysis window is dropped, correctly, and its effect lands in `unexplained`).

**Shipped 2026-09-21.** The design's v1 as written, in one PR, `learn_from: window`
included rather than deferred — its engine cost turned out to be one helper
(`_node_fit_end`) and a per-node trace-cache key, and shipping the schema
without the behaviour would have reserved a field that did nothing.

*What landed.* Parser: `Intervention` model and `MetricDefinition.interventions`
/ `fit_start`, with §4.1's rules (identifier names unique among parents and
interventions; `until` only on a pulse and not before `date`; `learn_from ∈
{history, window}`; refused on a formula node and under `provider: none`; an
off-grain date warns and snaps). Engine: `_intervention_columns` builds the
0/1 block over the fitted dates and drops a constant column under the #113
mechanism with two reasons — no instance inside the window, or on throughout
(the latter pointing at `fit_start`) — and `_intervention_component` puts the
coefficients on `beta_intervention` / `beta_intervention_raw = beta · y_std`,
a separate stacked axis; the block joins the collinearity design, the PPC mean
function (`ppc.conditioned_on_interventions`) and the sign check. `fit_start`
is applied after the `fit_end` cut, whole periods starting on or after the
date, and `_enforce_fit_length` names it when it is what made a window short.
RCA: a node with interventions is fitted even without parents; each fitted
intervention reports `estimate = beta_intervention_raw × window_delta` with a
posterior-only interval (the dates are facts, so nothing is bootstrapped), a
zero delta as `estimate: 0, ci_95: null, ci_status: indicator_unchanged`
(C4: never a zero-width interval), a non-finite posterior withheld by name
(rule 3); `unexplained` subtracts the sum; nothing enters `ranked_causes`.
API, MCP (`compact_rca` keeps the list; `RCA_HOW_TO_READ` gains one static
clause and `rca_how_to_read` one per-node line where a `claim`, an
`indicator_unchanged` zero or a drop changes what may be said; the guide's
ceiling moved 6500 → 6600 with its reason), UI (rows in the coefficient and
contributions tables, chips, the export's caveat block, dashed rules on the
PPC panel), and the docs.

*Choices the design left open, and why each went the MVP way.*

- **The window delta is not bootstrapped.** Parents' contributions carry a
  block-bootstrap interval on the window means; the indicator's window
  fraction is a fact about dates, so its interval is the coefficient's
  posterior alone. Resampling a 0/1 column would have manufactured
  window-sampling uncertainty about when a flip happened.
- **`learn_from: window` extends `fit_end` per node through the analysis
  window's last whole period for a step and through `until` for a pulse,
  never earlier than `analysis_start`**, so a window-mode intervention
  already in history changes nothing. The trace cache keys on that per-node
  `fit_end`, at the to-fit check, the fit and the read. The trend delta then
  reads the analysis window's own fitted states (`trend[:, min(t_an, T−1)]`),
  which is `trend[-1]` exactly on the default path.
- **`fit_window.extended_for` is RCA-only.** `GET /metrics/{name}` already
  carries `fit_end`; which declaration chose it is a fact about the analysis,
  not the fit.
- **The `provider: none` refusal is tree-level** (interventions need a series),
  and `fit_start` is allowed everywhere, including formula nodes, whose
  residual fit has a window too.
- **`interventions` is required to name `kind`** — a claim should be spelled
  out — and defaults `learn_from` to `history`, the design's stated default.
- **Not built:** interventions as what-if levers, a tree-level `events:`
  registry, cold-start interventions, `breakdown doctor` counting a node's
  `fit_start` in its readiness figure (it reports the loaded window's count).

*Measurement (§4.4), on `y = 0.5·x + step·1[t ≥ 40] + N(0, 1)`, x stationary
around 100 (sd 4), 91 fitted days, NUTS 300 × 4 after 500 tuning steps, seed 0.*
Series SD of y over the fit window ≈ 15 at step 30, so a step of 30 is ~2 SD.

| step | undeclared β (truth 0.5) | undeclared σ_obs (truth 1.0) | undeclared σ_trend (z) | undeclared PPC | declared β | declared σ_obs | declared σ_trend |
|---|---|---|---|---|---|---|---|
| 5 | 0.511 [0.458, 0.562] | 1.04 | 0.131 | ok | 0.514 [0.467, 0.562] | 1.03 | 0.013 |
| 15 | 0.488 [0.415, 0.570] | 1.07 | 0.168 | ok | 0.514 [0.466, 0.561] | 1.03 | 0.006 |
| 30 | 0.453 [0.322, 0.583] | **1.26** | 0.175 | ok | 0.515 [0.463, 0.565] | 1.03 | 0.004 |
| 60 | 0.387 [0.165, 0.625] | **2.09** | 0.176 | moderate (`min`, p = 0.09) | 0.515 [0.465, 0.565] | 1.03 | 0.002 |

**Corrected 2026-09-30 (S25): the undeclared σ_obs column at steps 30 and 60
was a sampler failure, not the posterior.** Re-run on the explicit latent the
same fits report 86 and 126 divergences with bulk ESS 55 and 27 (still R̂ up to
1.57 at `target_accept` 0.995 and 1,500 draws); with the level integrated out
they report 0 divergences, ESS 307 and 378, and σ_obs **1.02** at step 30 and
**1.65** at step 60 (stable across four seeds: 1.06–1.10 at 1,500 draws). The
undeclared PPC at 60 reads `ok` on the converged fit. The β columns, σ_trend
and every declared column reproduce within Monte-Carlo error (undeclared β
0.449 [0.329, 0.580] at 30, 0.378 [0.135, 0.610] at 60; world 6 β 0.931
[0.816, 1.051], declared 0.547 [0.487, 0.611], step 28.6 [26.5, 30.6]). So
the finding that stands is β's interval and bias; `test_world_1` no longer
pins σ_obs inflation. The table above is kept as measured.

**The co-stepping parent (world 6):** x itself steps by 30 on the same date.
Undeclared, β = **0.939 [0.822, 1.074]** against 0.5 — the level change
pushed onto the parent, which is the number a reader of the reporter's
`β_flip_comms` needs. Declared, β = 0.545 [0.481, 0.604], the step 28.6
[26.8, 30.5] against 30, and the collinearity check says `high` (|r| = 0.97)
naming `x` and `flip` together — correctly, because which of them "caused"
the step is not a determined quantity.

**One design expectation did not reproduce, and the test says so rather than
asserting it.** §4.3 test 1 expected the undeclared step to fail the PPC on
`resid_acf1` or `resid_max`. On this world it does not: the posterior absorbs
the step by inflating `σ_trend` ~40× (0.175 against 0.004 once declared) so
the level takes it over a few periods, and the residuals around it are not
autocorrelated enough to trip the check — `ok` through a step of 30, and
`moderate` on `min` only at 60. The §1.2 *consequences* — inflated `σ_obs`,
a widened and biased β, a shared fit that every RCA on the node inherits — are
what the test pins. The reporter's `severe` (a daily count with several steps
and a zero floor) is therefore not reproduced by one clean step on a Gaussian
series, and the reply to #114 should still ask for the four p-values: if
`min` is the one firing, S20 is the item, not this one.

Tests are `tests/test_interventions.py`: the parser rules, indicator and
fit-window arithmetic and MCP compaction in the fast loop; §4.3's worlds 1–6,
8 and 9 (plus a source node with a step, and a declared sign on an
intervention) marked slow. The invariants suite covers the new `FitResult`
fields, the render-site check for the two new node fields, and strict
encoding; `docs/yaml-reference.md`'s new example is executed by
`tests/test_docs_examples.py`.


## S25

**Status:** ✅ shipped 2026-09-30 (the roadmap row itself arrives with PR #143,
which files the item; its status flips to ✅ pointing here once both are on
`main`).

**Integrate the local level out with a Kalman filter** — per
[`speed_and_warm_analyses_design.md`](speed_and_warm_analyses_design.md) §2.

*What landed.* On the NUTS path `fit_metric` no longer builds `trend_z` or an
observed node. The likelihood with the level summed out is a scalar Kalman
filter (`_kalman_local_level_loglik`, a `pytensor.scan`, `a0 = 0, P0 = 0`)
entered as a `pm.Potential` on `y − (α + seasonal + Xβ + X_iv β_iv)`, sampled
with `compile_kwargs={"mode": "NUMBA"}`. After sampling,
`_attach_recovered_level` draws the level once per posterior draw by
forward-filtering backward-sampling in numpy (vectorized across draws, seeded
from the fit's `random_seed` on its own `SeedSequence` stream) and writes
`posterior["trend"]` with the old dims and shape; `rca.py` and the PPC read it
unchanged. The S3 replicates are `μ + trend + N(0, σ_obs²)` drawn from the
joint draws. `_nuts_diagnostics` summarizes `model.free_RVs` only, with
`kind="diagnostics"`. The dispatch is `_level_is_marginalized(inference_method)`
— NUTS only; ADVI keeps the explicit latent its k̂ was measured against. The
`pymc` floor rose 5.16.0 → 5.27.0, the first release whose pytensor requires
numba (5.16.0 resolved pytensor 2.23 and no numba at all).

*Same posterior, measured.* Three levels of evidence:

1. **Exact, no sampler** (`tests/test_kalman_level.py`): the filter's
   log-likelihood equals the dense Gaussian marginal `N(0, σ²_trend·K + σ²_obs·I)`
   (`K[i,j] = min(i,j)+1`) to 1e-9 at three scales, and 40,000 backward-sampled
   paths match the closed-form conditional `level | r` in mean (within 5 SE) and
   covariance.
2. **Calibration worlds, twelve seeds per path.** Six `fit_metric` fits from
   `tests/test_calibration.py`'s worlds (contemporaneous, lagged, null,
   unrelated parent, coverage world 0, and a source node), `draws=300`,
   `fit_end` = the analysis start, seeds 0–11 on each path. For every sampled
   parameter and `trend` at the first, middle and last period, the old→new
   shift in the posterior mean and both 94% HDI endpoints was scored against
   the seed-to-seed spread: **144 comparisons, mean z +0.02, RMS 1.04, 8 above
   |2|, worst +3.04** (the lower HDI endpoint of `σ_trend` on the lagged world,
   3.0e-5 vs 6.8e-5 — both at the HalfNormal's boundary). That is the
   distribution of noise. The old path threw divergences on 59 of 72 fits (up
   to 25 per fit); the new one on 24 of 72, at most 6.
3. **White Cube story B**, `fit_end = 2026-05-11`, seed 0, one run per path,
   z = difference over the combined MC standard error: worst |z| 2.45 across
   the four nodes' parameters, HDI endpoints and trend points (table in the
   PR). β: `sessions` 0.600 → 0.600, `trials_started` 0.931 → 0.931,
   `trial_conversion_rate` [0.427, 0.305] → [0.420, 0.307],
   `customer_churn_rate` −0.173 → −0.174.

A seeded test (`test_marginalized_level_samples_the_same_posterior`) pins the
equivalence on a small seasonal world with a parent.

*Faster, measured the same way on both sides* (M2 Max, 12 cores, one process,
`random_seed=0`):

| | before | after |
|---|---|---|
| `sessions` (709 days) | 33.1s | 8.8s |
| `trials_started` (709 days) | 6.9s | 6.4s |
| `trial_conversion_rate` (101 weeks) | 3.6s | 2.3s |
| `customer_churn_rate` (101 weeks) | 3.4s | 1.6s |
| **four fits** | **47.0s** | **19.1s** |
| cold story-B RCA (`POST /rca/net_new_mrr`) | 47.7s | 20.0s |
| same, chains under `forkserver` (Linux 3.14's default) | 58.7s (fits) | 21.6s (fits) |

The design's 66.4s cold baseline was measured differently (it included
process start-up); both columns here come from the same script. Short fits
are now compile-bound (numba ~2–3s per model): on the ~90-period calibration
worlds a fit takes 2.5–4s against 1.4–3s before. §2.6 of the design (reuse the
compiled model across `fit_end`) is the follow-up that removes that.

*Diagnostics changed meaning, on purpose.* `min_ess_bulk` used to be the
minimum over every trend state as well as the parameters; on a daily node it
was usually one level state's ESS. It is now the worst-mixing sampled
parameter. `sessions` 460 → 2,072, `trials_started` 390 → 562. `trials_started`
stays `suspect` — its S3 check is `severe` (`min` p = 0.004 → 0.000) on both
paths — but its 10 divergences are gone; `customer_churn_rate`'s PPC moved
`ok` → `moderate` on `min` p 0.116 → 0.092, a p-value within one of its own
standard errors of the 0.1 band edge.

*One re-pin, and it is a correction rather than drift.* The full suite's one
failure was `test_world_1_the_defect_reproduced`, which pinned S24's
"undeclared step inflates σ_obs > 1.15×" (measured 1.26×). Investigated, not
re-pinned: on that world the explicit path does not converge (86 divergences,
ESS 55; R̂ up to 1.57 even at `target_accept` 0.995 with 1,500 draws, one
chain parked at σ_obs ≈ 0.05), while the marginalized path does (0
divergences, ESS 307, four seeds agreeing at 1,500 draws). The converged
σ_obs is 1.02×. The test now pins what reproduces — β's wider interval and
biased mean, σ_trend's inflation, the declared fit's noise — and S24's section
above carries the correction beside its original table.


## Per-metric windows

**Status:** ✅ shipped 2026-09-15 (GitHub #112, second suggestion; PR follows
#121, which named the clip at load, and #126, which put the data edge on
`/health`).

**What was wrong.** `_align_to_spine` trims each series to its own covered
range — correctly — and `build_grained` then inner-joined every series at a
grain, so the shortest series at the grain bounded every sibling. A frozen
ad-spend feed ending 2026-08-08 cut a production tree's day grain to ten
periods; an event count with one row had cut it to one the week before. The
tree loaded, `/health` was ok, and every daily `run_rca` failed later with
"reference window not fully covered" while the metric responsible stayed
anonymous. #121 made the clip loud. This makes it unnecessary, which
`_align_to_spine`'s own docstring had called "the honest version".

**What shipped.** `build_grained` outer-joins within each grain over the
union of the metrics' ranges, reindexed onto the full run of periods so the
frame stays gap-free by construction (contiguity is now checked per metric on
its own frame *before* the join, so a hole inside one range is still refused
by name rather than vanishing into a `NaN`). Each metric's own first and last
period is recorded on `GrainedData.span_of`, and `series(m)` slices to it, so
no consumer of a series ever sees the `NaN` outside a metric's range and
nothing renders it as zero. `fit_frame` keeps its inner join — the only one
left — so a fit's window is the intersection of the node's range and its
parents', `MIN_FIT_PERIODS` is counted on that, `FitResult.dates` records it,
and `GET /metrics/{name}` gained `fit_window` in the shape the RCA node
payload already used. `derive_series` already inner-joined its parents, so a
derived formula node is undefined outside the range every input covers.
`_validate_coverage` names the series that stop short of a window
(`GrainedData.spans_at`): the refusal reads "`paid_spend` runs [2026-06-01,
2026-08-08]" instead of citing the grain. A target that does not read the
short metric is unaffected, and its RCA payload is byte-identical to the same
tree with the feed intact (tested).

`grain_clipping` (#121, unreleased) is replaced by `short_series` on
`GrainedData`, `/meta`, `/health` and MCP `get_tree`, because the fact worth
disclosing changed: not "the grain was cut to X" (nothing is cut) but "these
metrics stop at X, and analyses reading them cannot reach past it". One
WARNING per grain still names every short metric, its edge and the periods
short, and says in so many words that nothing was clipped and nothing was
filled (rule 1). `/health`'s `data_through` stays the *min* of the metrics'
edges — a stale feed is what a monitor is there to catch — and
`data_through_bounded_by` names the metric holding it there; `/meta` adds
`data_from` per metric.

**What it deliberately does not do.** Nothing fills. S21 (masking the
likelihood over undefined periods) is a different item and stays open. The
leading-gap *fill* in `_align_to_spine` (C18) rested partly on the inner join
— trimming one node's leading run would have deleted those periods for every
sibling — and now rests on its per-series argument alone; whether to trim
instead is a policy decision recorded in that docstring, not taken here. The
UI's tree-wide as-of anchor (the min `data_through`) is unchanged on purpose.

## Grill 2026-10-05

Roadmap C45–C64. The fourth hostile review ran against `1fd609f` and covered
the 39 commits since the third: S23, S24, S25, the warm pass, the duckdb
provider, per-metric windows, `sparse: true` and the C32 SQL roll-up. Three
reviewers swept the engine, the boundary and service surface, and the
frontend, docs and tests; the top findings were re-executed before being
written down.

**What it found.** Seven High, eleven Medium. The new statistics were sound:
the S25 Kalman marginal matches a dense Gaussian to 1e-14 and C32's two
roll-up paths agree. The defects were at the edges. A parent held at 4.99
was not recognised as constant and was published as a cause at -1.6e13
(C45). The duckdb provider loaded re-dated, all-zero or timezone-dependent
data behind a green `/health` (C46–C48). And the old meta-defect was back
between HTTP and MCP: the engine guard, the refusal mapping and the
`sql`/`bind` redaction each stopped one surface short (C51, C52).

**How it was fixed.** Six packages in parallel, split by file ownership, then
merged into one branch. The invariant tests (C61) were rewritten against
unfixed `main` with every catalogued violation marked as a strict expected
failure, so each marker failed loudly once its fix merged and had to be
deleted. That list is now empty and gone.

**What the rewritten tests found on their own** (C64): a what-if that crashed
with a `KeyError` when a co-parent of an affected formula node had no finite
baseline, and a Metric tab that recomputed max R-hat over the recovered level
states S25 deliberately excludes. Neither was in the review.

**What the fixes changed for a tree author.** A CSV time column whose dates
read day-first or month-first alike needs `bind.date_format`. A load in which
every metric returns no rows is refused. The duckdb provider reads only
inside `data_dir` unless `provider.allow_external_access: true`. A dimension
holding a real value named `__other__` or `__null__` is refused on slice
requests. With `BREAKDOWN_API_TOKEN` set, a caller who does not present it
no longer receives `sql`/`bind` from `/metrics/{name}`, raw load errors, or
metric names on `/health`.

**Left open.** Canvas cards draw a `sparse: true` metric's filled periods as
ordinary zeros, because `/series` has no per-point flag (C50's residual). A
time column derived or renamed inside `bind.sql` gets a warning rather than
the C46 refusal. The warehouse provider's `doctor` SQL check still passes on
zero rows. Dropped interventions carry no machine-readable case, so the UI
matches on the engine's reason sentence. The weakest load-bearing assumption
the review named (a coefficient learned before the window read as causal and
still valid inside it) is S14, S16 and S5, all still open.

## C65

**Status at compression:** ✅ shipped 2026-11-18 (0.3.1)

**A fit could run another fit's compiled code.** Found 2026-11-17 by two agents working in separate worktrees against one shared `~/.pytensor`: one saw an `IndexError` inside a numba-compiled node on a Gaussian fit that passed alone and on a private cache; the other a seeded fit of a four-parameter model that sampled `sigma_slope` near 2.69 under a HalfNormal(0.001) prior, three runs in a row, and passed alone.

*Mechanism.* PyTensor's numba backend generates every function from source, so they share a few names. numba separates same-named functions in compiled code with a `v<uid>` tag in the symbol; through PyTensor 2.38.2 the uid was numba's per-process counter, starting at 1. The on-disk cache key is built from the graph and does not contain it. Two processes that each compile a different graph first write entries with identical symbol names; a process that loads both keeps the first definition (`linkonce_odr`) and runs it for the second. The name also carries a tag built from a Python set, so two writers must share a string-hash ordering: 1.2% of process pairs over 300 sampled, every pair under a fixed `PYTHONHASHSEED`. breakdown's own code was not involved: it has no custom Op, the Kalman filter is a plain `pytensor.scan`, and PyTensor's key does cover graph structure and constant values.

*Reproduced from an empty cache*, pure PyTensor, three processes with `PYTHONHASHSEED=0`: compile `f`; compile `g`; load both, and `g(v)` returns `f`'s values. On release 0.3.0: fit `spend`; fit `refunds`; fit both, and `refunds` comes back with alpha 1.3204, sigma_obs 0.2219, sigma_trend 0.2383, which is `spend`'s posterior to four digits, R-hat 1.00, 0 divergences. Three nodes of different shape gave `sigma_obs = inf` or the `IndexError`. One node at two `fit_end` dates gave the clean-history fit the parameters of the fit that had trained through the anomaly, which is the RCA case. On the preserved copy of the shared cache, the failing sequence left two functions with different cache keys loaded under `numba_funcified_fgraph` uid 3.

*What noticed.* In every wrong-posterior case produced, the posterior predictive check went `severe` and `fit_quality` went `suspect`. R-hat, ESS and divergences never moved: the sampler converged, on the wrong density. A borrowed posterior from a similar series could plausibly pass the check; that was not produced.

*Fix.* PyTensor 2.38.3 draws the uid at random and is now the floor (PyMC 5.28 admits 2.38.2, which the lock and so the Docker images were on; a plain `pip install` already resolved a newer PyTensor). That is not sufficient alone: 2.38.3 reading a cache 2.38.2 wrote returns the wrong function exactly as 2.38.2 does. So `engine/compile_cache.py` points breakdown's cache at its own directory, `numba-unique-ids`, turns the cache off through `PYTENSOR_FLAGS` for child processes that never load the module, and has the forkserver preload it so sampling chains keep theirs. If the function ids are still numba's counter, the cache is turned off with a warning. A first cut also replaced numba's counter itself; the floor made that dead code and it was removed.

*Cost.* None on a warm cache. Turning the cache off instead measured about three times the wall time over four short fits, which is why it is only the fallback.

*Not fixed.* A seeded fit can still differ slightly between a cold and a warm cache (one seasonal node: `alpha` 0.0518 cold, 0.0532 warm and stable thereafter, on the 2.38.3 lock). That is a different, upstream effect, floating-point reassociation in cached code, and is inside Monte-Carlo error.

*Checked afterwards.* The S20 null run's Gaussian arm, which had used the shared cache, was rerun on a private one: 145 of 352 rows compared before the run was stopped for machine load, largest difference in `z` 0.004, no PPC status changed.

## C66

**Status at compression:** ✅ shipped 2026-11-23

**A stock fetched at a coarse grain was added up over each period.** Reported 2026-11-23 by two agents reading the code, then reproduced before anything was changed.

*Mechanism.* `kind` decides aggregation in exactly one place, `grains.resample_up`, which runs when breakdown resamples a finer parent up to a child. A node's *own* series is asked of the provider at the node's grain, and the provider folds the source's rows by the measure's aggregation. `dbt`/`duckdb` compile `SUM(measure)` grouped by `DATE_TRUNC(week)`; `local` runs `mf query --group-by metric_time__week`, which applies the measure's `agg`. `dbt_sql` already refused `agg: last` ("summing or averaging snapshots across a period is a different number entirely"), and nothing compared a `kind: stock` node against an `agg: sum` binding.

*Reproduced.* Through the `duckdb` provider, a daily MRR snapshot of 1000..1027 bound as a week stock with `agg: sum` loaded as 7021, 7070, 7119, 7168 — the weekly sums, with no log line. Through MetricFlow on the White Cube dataset, `mrr` (a `sum` measure, "as-of each day") returned 186,383 for the week of 2025-06-02 against 26,946 on its last day. The mock is not affected (it generates on the node's own spine), nor is `warehouse` (the author's SQL returns the finished series; the docs now say a stock's SQL returns the period-end level).

*Audit.* No bundled or hosted tree was affected. `knowledge/b2b_mrr_tree.yml` is mock; `cold_start_tree.yml` fetches nothing; the hosted White Cube demo's one coarse stock, `active_subscriptions`, is a `count_distinct` (1,590 for that week against 1,581 on its last day — distinct during the week, which the node's description already says). In the fake_companies scenario trees, Meridian's weekly `open_deals` and `open_pipeline_value` are `sum` measures over a daily deal-day table and read 7.2–8.1x their week-end level; Bristlecone's `trade_inventory_build` is a cumulative metric, which breakdown cannot verify and now names.

*Fix.* One table, `grains.STOCK_PERIOD_FOLDS`, says which aggregations a stock may be folded by (`last`, and `count_distinct`, which counts each entity once however many snapshots it appears in) and why each other one is not the level; `grains.stock_period_refusal` applies it when the source grain is finer than the node's. `loading.STOCK_FOLD_SOURCES` says per provider how the fold is known: from the binding (`duckdb`, `dbt`; the new `BindingSpec.time_grain`, default `day`, filled by the bridge from the manifest's `time_granularity`), from the semantic manifest (`local`; `non_additive_dimension` with `window_choice: max` is a closing snapshot, a derived metric folds as its worst input), or not at all (`cloud`, and `local` without its manifest on disk). `fetch_all_metrics` refuses before its first fetch, and `breakdown check` and `doctor` call the same function.

*Why unverifiable warns rather than refuses.* Refusing every coarse stock breakdown cannot see would refuse dbt Cloud trees and snapshot-served deployments wholesale — the hosted demo ships no dbt project — including the correct ones (a distinct count, a semi-additive measure), and the only remedy on offer, moving the node to day grain, changes what those metrics mean. Rule 1 allows a warning that names what could not be checked; it fires on every load and on `check`.

*Found with it.* `dbt_manifest.Measure` did not model the classic spec's `non_additive_dimension` (only the new spec's copy on `metric_aggregation_params`), so the bridge bound a classic-spec balance measure as a plain `sum`. It is now modelled, and skipped by the bridge for the reason the new-spec copy already was.

*Not built.* `agg: last` — a per-period last-snapshot window in the generated SQL — which would make the refusal's job a third remedy. Verifying a declared `time_grain` against the data (one distinct date per period per `grain_key`) belongs in `doctor`, and dbt Cloud's metadata API exposes each metric's measure aggregation, which would make `cloud` exact.


## S26

**Status:** ✅ shipped 2026-11-30 (branch `feat/s26-accumulation`, on top of
S21's unmerged PR #156, which lets an exit rate be undefined where the stock
opened empty).

**Accumulation identities** — design phases 1 and 2 of
[`time_and_correlated_causes_design.md`](time_and_correlated_causes_design.md)
(§3.1–3.4, §3.8). Devon's decisions of 2026-11-30 are recorded in that
document's §9.

*What landed.* `accumulates:` on a `kind: stock` with a `source`, in two
forms: Form F, `{inflows, outflows}`, `S[t] = S[t-1] + Σ in − Σ out`; and Form
R, `{inflows, exit_rate, outflows?}`, `S[t] = S[t-1](1 − h[t]) + Σ in`. The
parser sets the stock's parents from the block (inflows, then outflows or the
exit rate) and refuses every regression declaration on it. For Form R it adds
the exit rate as a node of the declared name: `kind: rate`, denominator the
stock one period back (`GrainedData.denominator_lag_of`), no parents, a name
collision refused. The loader derives it from the declared outflows
(`Σ out / S[t-1]`) or, without them, implies it from the stock
(`(S[t-1] + Σ in − S[t]) / S[t-1]`), and checks the identity over the whole
window: residual over gross flow above 1% on average, or above 5% in any
one period (`IDENTITY_BREAK`, added after the average alone missed
Meridian's one-week sync gap at 0.3%), warns with the worst periods, an
implied exit rate outside `[0, 1]` warns, and a `count_distinct` stock (which
C66 accepts) is named as not period-end. RCA replays the identity from the
level before the reference window: momentum (every path at its reference
value) is `components.momentum`, each path an exact Shapley player
(`contributions[].path`), `unexplained = gap − replayed gap`, measured or (an
implied exit rate) definitional, intervals from block-resampling the reference
periods. What-if propagates a Form R stock to `Σ in / h` with `steady_state`
and a `time_to_equilibrium` warning, and refuses a scenario through a Form F
stock. `POST /analyze` fits the identity's residual as a fetched formula's.
API, MCP (with `how_to_read` lines that fire only on the fields) and both UI
surfaces carry it; the UI was opened on a served Form R and Form F tree and
looked at (rule 5).

*The ranking change, found with it.* The fake_companies phase-0 runs (the
coordinator, 2026-11-30) showed that a node's `ranked_causes` score includes
everything its parents explain, so an ancestor can never outscore its child: an
implied-cycle-time parent of `open_deals` made the largest contribution with an
interval clear of zero, and `open_deals` still ranked first every time. Under
Form R that would put the stock above the exit rate that moved it. An
accumulating stock is now scored on what its paths leave to it (its score times
`1 − Σ` its paths' hop weights): the momentum and the residual. Narrow on
purpose; the same double count exists for every intermediate node, and S12 is
where that belongs.

*Measured,* on the seeded weekly worlds of `tests/synthetic.py` (design
Appendix A.1's two-class pipeline, 50 arrivals a week, reference weeks 32–39,
analysis 40–45):

| World | Form | Gap | Momentum | Inflow | Exit rate / outflow | Unexplained | Top ranked |
|---|---|---|---|---|---|---|---|
| Stall (exits ÷ 1.6) | R, implied | +42.9 | −0.56 [−1.24, −0.02] | −0.69 [−2.12, 1.09] | +44.2 [43.1, 45.1] | 0 (definitional) | exit rate 0.95 |
| Stall | R, outflows | +42.9 | −0.56 | −0.69 | +44.2 | ~1e-14 (measured) | exit rate |
| Stall | F | +42.9 | −4.04 [−9.18, 0.34] | −0.75 [−9.51, 9.96] | +47.7 [42.1, 52.6] | ~1e-14 | `closed_deals` 0.89 |
| Surge (arrivals × 1.4) | R, implied | +25.6 | −0.56 | +40.6 [39.8, 41.7] | −14.5 [−14.8, −14.2] | 0 | inflow 0.46 |
| Surge | F | +25.6 | −4.04 | +69.2 | −39.6 | ~0 | tie at the hop-weight cap |
| Write-off of 40 in week 40 | F | −28.2 | −4.04 | −0.75 | +16.6 | −40.0 (measured) | `closed_deals` |

With a formula child (`pipeline_value = open_deals × deal_size`) as the target,
the stall ranks the exit rate 0.95 and `open_deals` 0.03. The Form R
equilibrium moves 151 → 237 while the e-folding time goes 2.5 → 4.2 weeks; a
20% cut in the exit rate moves the steady state 152 → 191, 95% of the way in
about 10 weeks. Two readings worth carrying: Form F credits the outflow that
only reacted to a bigger stock (the surge row), and the aggregate exit rate
moves with composition (it *rose* in the surge, because fresh arrivals are
more of the fast kind).

*Deviations from the design.* The accrual curve (actual path minus baseline
path, per period) was not shipped: it is a per-period series on a per-node
payload, which `test_no_per_node_payload_carries_a_series` forbids (roadmap
S10's placement rule), and it belongs behind its own route; the replay that
would produce it is in `rca._replay_gap`'s loop. The residual is *measured*
on the payload in window-over-window mode and *fitted* only on request
(`POST /analyze`); innovation mode, which is what reads the fitted residual,
is phase 4. The exit rate's parents (a regression of the exit rate on
something) are refused for now. The decomposition lives in `engine/rca.py`
rather than a new `engine/accumulation.py`, because a new module needs a line
in `AGENTS.md`'s repository map, which this change did not edit.

*Not built.* Onset (phase 5), cause groups and the Owen value (phase 6),
distributed lags, `interpretation`, `diagnostic_of`, and the Meridian Form R
rebuild in fake_companies, which is a separate step.
