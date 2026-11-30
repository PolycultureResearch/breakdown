# Time and correlated causes in RCA: accumulation, onset, and surprises that move together

**Status:** phases 1 and 2 built 2026-11-30 (roadmap S26, branch
`feat/s26-accumulation`): `accumulates:` in both forms, load-time
verification, the window-over-window decomposition and the what-if steady
state. Devon's decisions on §9's questions are recorded there; where they
changed this document, the text says so. Phases 3 to 7 are design only.
Opened 2026-11-30 from the Meridian `legal_backlog` evaluation case. It sits beside
[`innovation_rca_design.md`](innovation_rca_design.md) and uses its
vocabulary: a node's **innovation** is what it did minus what its own model
predicted given what its parents actually did. Most of what follows assumes
innovation RCA exists; §8 says which parts do not. The roadmap rows are
**not** edited by this document; §10 lists the proposed rows for Devon to
accept or reject.

The worked numbers in §1.2 and §3.3 come from two deterministic toy models
whose full code is in Appendix A. They illustrate mechanisms. They are not
measurements of the engine or of a fake_companies world.

---

## 1. The case

### 1.1 Meridian, `legal_backlog`

The fake_companies Meridian config plants `legal_backlog` as a level shift of
`cycle_time_scale` to 1.6 from 2025-05-05 to 2025-06-15: every pipeline stage
takes 60% longer for six weeks. Nothing about demand changes.

The canonical Meridian tree (`examples/breakdown_meridian_tree.yml` in
fake_companies, as of commit `16e4b37` on the cycle branch) models the
pipeline like this. Every node is weekly.

| Node | Kind | How it is declared |
|---|---|---|
| `leads` | flow | source, "deals created" |
| `qualified_deals`, `proposals_sent`, `negotiations` | flow | each learned on the stage before it, at that stage's lag |
| `deals_won` | flow | learned on `negotiations`, lag 1 |
| `deals_lost` | flow | learned on `leads` |
| `closed_deals` | flow | formula `deals_won + deals_lost` |
| `pipeline_age_days` | rate | source, Σ age / open deals at week end |
| `open_deals` | stock | learned on `leads` and `pipeline_age_days`, loose trend (`sigma: 0.2`) |
| `open_pipeline_value` | stock | learned on `open_deals` |

The tree's own comments are candid about the workarounds. `open_deals` is
explained by `leads` and `pipeline_age_days` as "the analyst's Little's-law
model, read with that in mind, not an independent cause", and "the onset of a
stall, before the age climbs, is left in the local level". Pipeline age
"trails the pile-up: in the first week or two of a backlog the stalled deals
are young ones held at the lead stage, so the age dips before it climbs."

Reported by the evaluation work (2026-11, not yet in the repo): over the
declared window, `open_deals` rises about 11% at once, while
`pipeline_age_days` first falls about 5% and peaks after the window ends. An
innovation RCA of `open_pipeline_value` ranks `open_deals`' own innovation
first (0.94) and `pipeline_age_days` second (0.12). Devon's reading is that
age is the more specific answer ("deals are taking longer") and `open_deals`
is not wrong but less specific, since an analyst seeing "more open deals"
first suspects more deals arriving. The evaluation now accepts several roots,
and a Little's-law implied cycle time (open deals ÷ exits per week) is being
tested as a node that is both early and specific.

The fake_companies commit that introduced `pipeline_age_days` (`f389943`)
reports a different summary of the same metric: it "rises about five days
into legal_backlog (+9.9% over the window, established on three seeds)". The
two are not necessarily in conflict, since a window mean can be positive
while the first weeks are negative, but the sign of age over the declared
window is not settled. §9 lists it as a measurement to make before anything
is built on it.

### 1.2 The same shape in a toy

Appendix A.1 simulates a pipeline with 50 arrivals a week, half of them fast
deals (70% exit in any week, including the week they arrive) and half slow
ones (15% a week). A stall divides every exit probability by 1.6 for six
weeks. Changes against the eight weeks before:

| Week of stall | Open deals | Exits | Mean age | Exit rate (exits ÷ last week's open) | Open ÷ exits |
|---|---|---|---|---|---|
| 1 | +12.5% | −37.5% | −3.8% | −37.6% | +79.8% |
| 2 | +21.5% | −27.5% | −4.2% | −35.5% | +67.6% |
| 3 | +28.6% | −21.3% | −2.9% | −35.2% | +63.3% |
| 4 | +34.3% | −17.2% | −0.7% | −35.6% | +62.2% |
| 6 | +43.2% | −12.4% | +4.6% | −37.0% | +63.5% |
| 3 weeks after | +18.6% | +12.4% | +17.7% | −8.4% | +5.5% |
| **Window mean** | **+29.9%** | **−21.7%** | **−0.9%** | **−36.2%** | **+66.5%** |

Four things the toy shows, each of which carries into the design.

- **The stock moves at once.** Open deals rise in week one. A stock is not a
  lagged response to anything; it integrates its flows, and an integral
  starts moving the moment its integrand changes.
- **The average lags and flips sign.** Mean age dips for three weeks, crosses
  zero in week five, and peaks four to five weeks after the stall ends. Over the
  stall its window mean is −0.9%: a 60% slowdown reads as "slightly younger
  pipeline".
- **The window decides what counts.** Read over the stall window, age says
  nothing. Read over a window ending three weeks later, it is the largest
  move in the table.
- **The exit rate is early, specific and flat.** It steps down in week one
  and holds within two and a half points for the whole window. It names the mechanism
  ("deals stopped leaving") and has a clean onset. The tree does not contain
  it.

The first three are not defects of a metric tree. They are what time does to
stocks and averages, and a tree that declares its stocks as stocks can
compute them exactly (§3). The fourth is an authoring gap the engine can help
close (§3.2, §5.3).

## 2. A tree is already a template over time

The criticism this design answers is that metric trees cannot handle time
lags. They can. A breakdown tree with its per-node fits is a **two-slice
temporal Bayesian network** (Dean & Kanazawa, 1989; Murphy, 2002): a template
for one period, unrolled over every period in the window.

What the engine does with time today, checked against the code:

- **Within-slice edges.** An unlagged parent enters its child's regression in
  the same period (`_prepare_series` in `breakdown/engine/model.py`).
- **Between-slice edges.** `lags: {parent: k}` shifts a parent back `k` grain
  steps before fitting, and RCA reads a lagged parent over windows shifted
  back by the same `k` (`shift_periods` in both attribution paths of
  `rca.py`), publishing them as `parent_windows`. With `formula`, lags declare
  a cohort-aligned exact identity.
- **Self-transitions.** Every fitted node carries a local level,
  `trend[t] = trend[t−1] + η[t]`, which is a hidden state with an edge from
  `t−1` to `t`. S8 adds a slope state. Under NUTS both are integrated out by a
  Kalman filter (S25).
- **Kind-aware aggregation.** Flows sum, stocks take the last value, rates
  recompute from components, and a stock's window value is the mean of its
  period-end levels (`node_window_value` in `engine/windows.py`).
- **Dated events.** `interventions:` declares a step or pulse on a node's own
  axis (S24).
- **Two-window comparison.** RCA explains `mean(analysis) − mean(reference)`.
  S23 publishes how sensitive the answer is to the reference block.

Fitting node by node is legitimate for the same reason a DBN factorizes:
every node's parents are observed, so the joint likelihood of the series
splits into one conditional per node. That argument has a precondition, and
§4 is about what happens when it fails: no unobserved state may be shared
between nodes.

So the tree handles delay. What it lacks are three narrower things:

1. **Exact self-transitions with declared flows.** The local level is a
   *learned* self-edge. A stock whose next value is its last value plus
   inflows minus outflows has an *exact* one, and the tree cannot say so.
   Every canonical fake_companies tree works around this (§3.2).
2. **Kernels.** A lag is a single shift. An effect spread over several
   periods has no declaration.
3. **Reporting when.** The payload says how much each node moved over a
   window. It does not say when the move started, whether it was still
   moving at the window's end, or whether it changed sign inside the window.

## 3. Time

### 3.1 A window gap is a kernel over the path

Every number RCA explains is a functional of a series over two windows. For a
flow that functional is a flat average. For a stock it is not, and working it
out explains most of §1.2.

Take a stock `S` with net flow `N[t] = inflow[t] − outflow[t]`, so
`S[t] = S[t−1] + N[t]`. Let the reference window have `m` periods and the
analysis window `n`, adjacent. Breakdown reports a stock's window value as the
mean of its period-end levels. Then, exactly:

```
gap(S) = mean_an(S) − mean_ref(S)
       = Σ_{s in ref} ((s − r₁)/m) · N[s]  +  Σ_{s in an} ((b − s + 1)/n) · N[s]
```

where `r₁` is the reference window's first period and `b` the analysis
window's last. The weights rise from 0 to `(m−1)/m` across the reference
window and fall from 1 to `1/n` across the analysis window. **A stock's gap is
a tent-weighted sum of its net flows across both windows.** (Verified
numerically in Appendix A.2.) If the windows are not adjacent, every period
between them enters with weight 1.

Three consequences:

- A stock's gap is never "about the analysis window" alone. Net flows in the
  second half of the reference window carry most of the weight on the left of
  the tent. That is the "carried-in" term, and it is not mysterious: it is the
  reference window's own late flows.
- A stock growing at a constant net flow `N̄` has a gap of `N̄ · (m + n)/2`
  with nothing having changed. That is momentum, and it belongs beside
  `components.trend`, not in a cause's share.
- Flows early in the analysis window weigh more than late ones. A stall that
  starts on the window's first day is fully counted. One that starts in its
  last week is counted at `1/n`.

Lags, distributed lags and accumulation are all kernels of this kind. The
window choice selects the kernel, and that is why the same incident can look
large in one node and absent in another (§3.7).

### 3.2 Accumulation as a declared identity

**The gap, in the trees we already have.** Each of the four canonical
fake_companies trees has a stock, and each author worked around the lack of
an accumulation identity in writing:

| Tree | Stock | What the author did |
|---|---|---|
| Meridian | `open_deals` | regressed on `leads` and `pipeline_age_days`, loose trend, "the analyst's Little's-law model" |
| Bristlecone | `trade_inventory_build` | regressed on `shipped_cases` and `pos_units`, "a local level carrying last week's balance; the level steps by the week's net flow, hence the loose trend" |
| Alpenglow | `customer_base` | a source: "the running total of converting_sessions, which a tree cannot state as an edge (an edge is level on level, not an integral)" |
| White Cube | `active_subscriptions` | a source, while `churned_subscriptions` is the formula `active_subscriptions * customer_churn_rate` |

Four of four is enough evidence that this is a missing construct and not a
niche.

**Proposal.** A stock may declare that it accumulates. Two forms.

*Form F (flows)*, the linear bookkeeping identity:

```yaml
# Accepted since S26 (2026-11-30).
- name: open_deals
  source: meridian.metrics.open_deals
  grain: week
  kind: stock
  accumulates:
    inflows: [leads]
    outflows: [closed_deals]
```

meaning `S[t] = S[t−1] + Σ inflows[t] − Σ outflows[t]`. The inflows and
outflows become the node's parents. No cycle arises as long as no outflow
depends on the stock, which holds for Meridian (`closed_deals` is built from
`negotiations` and `leads`).

*Form R (rate)*, the exit-rate identity:

```yaml
# Accepted since S26 (2026-11-30).
- name: open_deals
  source: meridian.metrics.open_deals
  grain: week
  kind: stock
  accumulates:
    inflows: [leads]
    exit_rate: deal_exit_rate   # outflow[t] = exit_rate[t] · S[t−1]
    outflows: [closed_deals]    # optional: derive the exit rate from these
```

meaning `S[t] = S[t−1] · (1 − h[t]) + Σ inflows[t]` with `h = deal_exit_rate`.
**As built (§9 Q2):** the engine derives `h` and adds `deal_exit_rate` to the
tree itself; the author writes no SQL and does not declare the node.
The outflow is no longer a separate parent, which is what keeps the static
graph acyclic: a declared `closed_deals = open_deals × exit_rate` with a lag
would put `open_deals` upstream of its own outflow. Form R can equally be
written with a residence time `W = 1/h` (`residence: implied_cycle_weeks`),
which is the Little's-law node being tested (§3.4). (Not built: the exit rate
is the only parameterization S26 ships.)

Form R is the one that produces a single specific root for `legal_backlog`:
the stall *is* a fall in `h`. Form F produces a group of stage flows that all
fall together (§4.2), which is also correct and less readable.

**What the identity is, and is not.** The accounting in both forms is exact.
Nothing is learned to state that a stock changes by its flows. What Form R
adds is a parameterization: it says outflows scale with the stock. That is a
modeling choice, a one-compartment model of a multi-stage pipeline, but it is
still an identity on observed series, because `h[t]` is defined as
`outflow[t] / S[t−1]` and the engine can check it.

**Load-time rules**, following rule 1 (refuse rather than approximate):

- The stock must be a period-end level. C66 already refuses a stock the
  provider would sum. A `count_distinct` stock, which C66 accepts as
  "entities active at any point in the period", does not satisfy the identity
  exactly: White Cube's `active_subscriptions` is distinct subscriptions
  active *during* the week. Such a stock is accepted with the mismatch
  reported, not silently treated as closing.
- Flows finer than the stock are summed up to the stock's grain, as today. A
  stock finer than its flows is refused.
- All terms must be in one unit. Bristlecone's identity needs units shipped,
  not cases, so the author adds a formula node converting cases to units
  before declaring it. The parser cannot check units; `breakdown doctor` can
  check that the identity closes (next item).
- A sourced accumulation node is verified like a sourced formula: at load,
  over the whole window, with the worst periods named. Its residual is then
  fitted as a formula residual is fitted today, so a standing definitional
  mismatch lands in the level and a sudden one, such as Meridian's planted CRM
  sync gap, lands in the node's innovation, which is exactly the "identity
  stopped holding" verdict of innovation RCA §4.1. **As built:** the check
  warns rather than refuses (the data may be right and the declared flows
  incomplete, and a refusal would stop the whole tree over one node), measures
  the residual against the gross flow rather than the level, and, for an
  implied exit rate, counts the periods where it leaves `[0, 1]`. The residual
  is reported as the stock's measured `unexplained` in window-over-window RCA
  and fitted on request (`POST /analyze`); innovation mode, which reads the
  fitted residual, is phase 4.
- At most 10 inflows plus outflows, the formula cap, though the attribution
  in §3.3 only needs a handful of players.

**What it costs.** No new statistics. A parser branch, a residual definition,
and the attribution below. It does not depend on innovation RCA.

### 3.3 Attribution across time, and the carried-in term

This is the main open design question in the brief. Here it is worked
through.

**Window-over-window mode.** Run the identity's recursion forward from the
stock's observed value at the reference window's start. Define a baseline
path in which every inflow and the exit rate (or every outflow, in Form F)
are held at their reference-window means. Then the gap splits into:

- **momentum**: the baseline path's own gap. It is what the stock would have
  done anyway, given where it started and the reference flows. In Form R it
  is the stock relaxing toward its equilibrium `Σ inflows / h`, which is
  Little's law (§3.4). In Form F, or a pure accumulation like Alpenglow's
  `customer_base`, it is the `N̄ · (m+n)/2` of §3.1.
- **a Shapley value per path**: the inflow paths and the exit-rate path are
  the players. A coalition takes those players at their actual values and
  the rest at baseline, and its value is the gap of the replayed recursion
  minus momentum.

In Form F the identity is linear, every interaction is zero, and each path's
Shapley value is just its own tent-weighted deviation. In Form R the exit
rate multiplies the stock, so inflow and exit rate interact, and exact
Shapley over two or three paths takes four to eight replays of a recursion as
long as the two windows. That is cheap, and rule 4 is satisfied trivially.

**Players are paths, not periods.** Shapley over `(path, period)` pairs would
attribute "which week" exactly, at `2^(players × periods)` cost: 2^24 for two
paths over a twelve-week span. Rule 4 forbids it, and the convention it would
impose on the cross-period interactions has no meaning anyone would defend.
"When did the gap accrue" is answered instead by the **accrual curve**: the
actual path minus the baseline path, per period. It is exact, it is the
departure's own time profile, and it feeds §3.6 and §3.7. **As built:** not
shipped. It is a per-period series, and roadmap S10's placement rule
(`test_no_per_node_payload_carries_a_series`) keeps series off per-node
payloads; it belongs behind its own route, built with phase 3.

**The carried-in term: a component, not a player.** There are two coherent
ways to treat the stock's level at the start of the reference window.

1. As a third player, with its baseline at the equilibrium
   `Σ inflows_ref / h_ref`. The empty coalition then has a gap of exactly
   zero, and the whole gap is attributed.
2. As a fixed fact, with momentum reported beside the contributions, the way
   `components.trend` is.

Appendix A.2 runs both on a synthetic stall (exit rate 0.20 → 0.14, inflow
flat with noise). Total gap 24.08. Option 1: starting level 6.37, inflow
1.19, exit rate 16.52. Option 2: momentum 6.57, inflow 1.19, exit rate
16.33. They differ only by the interaction between the starting level and
the exit rate, which option 1 hands partly to the starting level.

I recommend option 2. The starting level is not something that changed in the
window. It is the consequence of flows before the reference window, and the
reference already contains them. Making it a player lets it take credit for
part of what the exit rate did. Momentum as a component also lines up with
how the engine already reports trend: "nobody's fault", in the payload's own
words, and not ranked.

**Innovation mode.** Here the carried-in problem mostly disappears. Each
node's fit ends where its window starts, so the stock's starting level is
observed and is the forecast's starting point. The expected path replays the
identity with each flow or rate at its own forecast (draw by draw, so
uncertainty composes). The departure is actual minus expected, attributed
over the paths as above, and momentum is inside "expected". A Form R stock
then has an innovation only through its residual, so it cannot outrank the
exit rate that moved it. The `legal_backlog` ranking problem of §1.1 stops
being a ranking problem: `open_deals` is no longer a candidate root.

What innovation mode does *not* see is a departure that began before the
window. The fit ending at the window's start has absorbed part of it into the
starting level and, for a node with a slope, into the slope. Innovation RCA
§6 measured this on White Cube story B: starting the window two weeks late
halved the root's `z`. That case is §3.7's "onset before the window" flag,
not something attribution can repair.

**Intervals.** In innovation mode the interval comes from the forecast draws
of each flow and rate, draw-aligned through the recursion. In
window-over-window mode the decomposition is exact arithmetic on observed
data, like a formula node's. Its uncertainty is in the baseline, the
reference-window means, and resampling the reference flows with the existing
block bootstrap gives an interval on momentum and on each path's share. A
reference block of one period withholds it under the existing
`ci_status: degenerate_single_period`.

### 3.4 Little's law, and what an implied cycle time measures

For a system in steady state, the mean number in the system equals the
arrival rate times the mean time in the system, `L = λW` (Little, 1961). Form
R's equilibrium is the same statement: `S* = λ/h`, so `W = 1/h`. The
Little's-law node is the exit rate inverted.

Two implied cycle times can be computed from the tree, and they behave
differently:

| | `W_out = S / outflow` | `W_in = S / inflow` |
|---|---|---|
| Stall (exits slow, arrivals flat) | jumps at onset (+80% in week 1 of the toy) | climbs as the stock fills (+12.5% → +43%) |
| Demand surge (arrivals up, exits lag) | climbs as the stock fills | falls at onset |
| Demand drought | falls as the stock drains | jumps at onset |

So `W_out` is early and specific for a stall, as hoped, and it is also
ambiguous: a demand surge raises it too, gradually. What separates the
stories is the pair, or better the decomposition of §3.3, which says directly
whether the stock moved because arrivals changed or because exits did. That
is the discriminating check of §5.3.

Three cautions, all of which belong in `docs/model.md` once any of this
ships:

- **Little's law is an equilibrium or long-interval statement.** Over a
  finite window it holds exactly only when the window starts and ends with
  the system in the same state (Little, 2011). Mid-stall, `S/outflow` is a
  turnover time, not the mean duration any real deal will have.
- **Mean age is not cycle time.** The mean elapsed time of the items
  currently in the system is a length-biased statistic. In a stationary
  M/G/∞ system it is `E[W²] / (2·E[W])`, not `E[W]`, so it depends on the
  spread of durations as well as their mean, and in a transient it depends on
  the age mix of recent arrivals. That is the mechanism of age's dip: the
  first deals a stall holds back are young ones. `pipeline_age_days` is a
  state statistic of the stock, which is why it is a good description and a
  poor cause.
- **An aggregate exit rate is a mixture.** In the toy, after the stall ends
  and both classes' exit probabilities are back at baseline, the aggregate
  rate stays 4% to 8% low for weeks, because the stock now holds more slow
  deals. A one-compartment rate moves when the composition moves. Per-stage
  stocks, each with its own identity, separate the two, and Meridian already
  has the stage-entry flows they would need. Slicing the exit rate by stage
  would answer the same question with less authoring.

### 3.5 Distributed lags, and how they relate to accumulation

[`rca_lag_assessment.md`](rca_lag_assessment.md) §4 assessed distributed lags
in August and deferred them: no tree was blocked, a weekly point lag already
integrates a daily spread, the lag scan's `flag_distributed` should come
first, and learned kernel weights (a Dirichlet simplex) were ruled out. It
reserved the mapping syntax `lags: {p: {center, width}}` for a fixed kernel
and disallowed distributed lags on formula nodes permanently. The lag scan
has not been built (no `lagscan` module exists).

The brief proposes a learned geometric kernel, the adstock of media-mix
modeling (Broadbent, 1979; Jin et al., 2017). The key observation is that a
geometric kernel *is* an accumulation. If a stock decays at a constant rate
`h` and is fed by `x`, then `S[t] = Σ_k (1−h)^k · x[t−k]`: a Koyck (1954)
distributed lag with decay `λ = 1 − h`, and long-run multiplier
`1/(1−λ) = 1/h`, which is Little's law again.

That gives a clean rule for when to use which:

- **The stock is measured** (open deals, inventory, subscribers): declare the
  accumulation (§3.2). The decay is observed every period, it may change, and
  its change is a candidate root.
- **The stock is not measured** (awareness, goodwill, a backlog nobody
  tracks): a geometric kernel on the edge infers a constant decay from the
  flows alone. One extra parameter, `λ ~ Beta(a, b)`, normalized so `β` stays
  the long-run effect and steady-state what-if is unchanged.

I agree with the earlier deferral in substance and would revise it in one
place. The geometric kernel is one parameter, not a simplex, so the
Dirichlet objection does not apply to it. Its identifiability problem is
real, though: a decay near 1 is a slow drift, which the local level also
explains, and on a growing business it competes with `β` the way S8's slope
does (innovation RCA §6.2). So the order stays detector first: build the lag
scan, and add the geometric kernel only when `flag_distributed` fires on a
real tree. Formula nodes stay excluded. The syntax needs a decision (§9),
since `{center, width}` was reserved for a fixed kernel and a learned one
needs a different shape, for instance `{kernel: geometric}`.

### 3.6 Onset: when each node's surprise began

Innovation RCA scores a window-mean departure. The brief adds a per-node
onset date. The obvious source is the per-period innovation, and the obvious
source is wrong for this job.

Innovation RCA's per-period innovation is an `h`-step forecast error from a
fit that ends at the window's start. For a node whose model carries a level,
that error *accumulates*: one shock in week one shows in every later week's
error. Its time profile is the accrual curve, which is what §3.7 needs, and
it is not an onset signal.

The onset signal is the **one-step-ahead prediction error**, which is the
classical meaning of "innovation" in state-space models (Harvey, 1989;
Durbin & Koopman, 2012). Run the node's Kalman filter forward through the
window with its parameters at their posterior draws, updating the level each
period. The standardized one-step errors are independent under the model.
After a break, the filter adapts, so the errors spike at the onset and decay,
rather than staying large. Harvey & Koopman (1992) and de Jong & Penzer
(1998) use exactly these, and the auxiliary residuals of the level, to tell
an outlier from a level break. The engine has the filter already (S25); for
nodes on the explicit-latent path (S20 likelihoods) the equivalent is the
posterior predictive of each period given the last.

**A posterior over the onset date.** Model the standardized errors as having
mean zero before `τ` and an unknown shift after, with a uniform prior on `τ`
over the candidate periods. Enumerating `τ` is linear in the number of
periods, and integrating the shift out under a Normal prior is closed-form.
The output is a posterior over dates and a credible interval, never a
p-value. Roadmap 3.10 already plans Bayesian online changepoint detection
(Adams & MacKay, 2007) on raw series for suggested windows; running it on
standardized one-step errors instead removes the trend, the seasonality and
what the parents explain, and that is the difference between "the series
changed" and "this node's own mechanism changed".

**Precedence as evidence, inside the declared graph.** If `A` is a declared
ancestor of `B` with total lag `k`, a credible onset for `B` before
`onset(A) + k` is evidence that `A` did not cause `B`'s departure in this
incident, and that `B`'s surprise entered at `B` or through another path.
That is a statement about a declared edge, in the same family as
`expected_signs`: the graph is not searched and no edge is proposed. Granger
(1969) precedence across undeclared pairs would be discovery, which stays off
the roadmap.

Three limits, to be stated wherever onset is published:

- **Detection delay depends on noise.** A noisy node's onset is found later
  than a smooth one's for a simultaneous break. Compare onset posteriors,
  never point dates, and do not call a two-period difference a precedence
  when the intervals overlap.
- **Stocks break softly in one-step errors.** A stall shows in a stock's
  one-step error as a persistent small excess per period, not a spike. Its
  onset interval is wide. With the accumulation identity declared, the
  stock's onset is the onset of whichever path moved it, which is where to
  read it.
- **Grain bounds resolution.** A weekly node cannot date an onset closer than
  a week, and a monthly one a month.

### 3.7 Window diagnostics

Three flags, each computed from the accrual curve or the onset posterior, and
each a disclosure rather than a correction.

- **Still moving at window end.** The posterior probability, over forecast
  draws, that the departure in the last third of the window exceeds the
  window mean in the same direction. Age in §1.2 would carry it; so would
  `open_deals`, which is still climbing at the end of the stall.
- **Onset before the window.** The onset posterior puts appreciable mass
  before `analysis_start`. The fit has absorbed part of the departure, and
  every number for the node understates it. This is the late-window leak
  innovation RCA §6 measured.
- **Sign change inside the window.** The accrual curve crosses zero, with the
  two phases' signs and dates. Age's −4% then +5% path is the example, and a
  window mean of −0.9% is the number that most misleads without it.

Each flag may come with a **suggested window**: start at the onset
posterior's median, or end where the accrual curve stops rising. Model.md is
blunt that "re-running with different windows is a search" (S15), so the
suggestion must come from the engine's own posterior and be recorded on the
payload of any run that adopts it (`window_source: onset_posterior`), so a
reader can tell a window chosen from the incident from one chosen from the
result. When the window already ends at the latest data, "extend the window"
means "re-run when more periods land", and the payload should say that
instead of naming a date that does not exist yet.

### 3.8 Consequences for what-if

Simulation is steady-state and ignores lags, "on the argument that a lagged
effect still fully arrives eventually" (white paper §2.6). With an
accumulation declared, the steady state of a stock is defined: in Form R it
is `Σ inflows / h`, which is Little's law. A pure accumulation (no exit rate)
has no steady state, and a what-if on it should be refused by name rather
than propagated. The new disclosure is time to equilibrium: a stock relaxes
toward its new level with an e-folding time of about `1/h` periods. For open
deals turning over every five weeks that is weeks. For a subscriber base
churning 2% a month it is about four years, and a steady-state answer for it
describes a business nobody will see this year. The what-if payload should
carry that time beside any stock it moves.

## 4. Correlated causes

### 4.1 Chains

Innovation RCA resolves a chain without any preference for upstream nodes.
If `users → trials` and the trial rate held, `trials`' innovation given
`users` is near zero, and the surprise sits at `users`. That is the White
Cube result in innovation RCA §6: the planted root first in eight of eight
runs where the current ranking managed three.

It holds on one condition, which the brief leaves implicit: **the edge must
be right.** A wrong lag, a nonlinear response fitted as a line (white paper
§2.1), or scale confounding gives the child an innovation the parent caused,
and the chain then shows two surprises where there was one. The existing
diagnostics (`sign_warnings`, `ppc_status`, the lag scan when it exists) are
the defense, and a two-node group with a declared edge between them is the
symptom to watch for (§4.3).

### 4.2 Common causes, and why per-node fitting cannot see them

§2's factorization needs every shared influence to be an observed parent.
When an unobserved driver moves two nodes, that fails. In Pearl's terms the
model is semi-Markovian (Pearl, 2009): a latent common cause is a bidirected
edge the tree does not have. The symptom is specific. Under the declared
graph, the nodes' innovations are independent. A latent shock makes several
of them depart at once, in a pattern the graph does not explain.

`legal_backlog` is this case twice over.

- **In the tree as authored**, `pipeline_age_days → open_deals` is a declared
  edge, but it is bookkeeping, not mechanism: age's denominator is
  `open_deals`, and both are states of one population. The latent driver is
  the exit rate. Worse, the edge works against the right answer. Age dipped
  early, the fitted coefficient is positive, so the model expected *fewer*
  open deals and `open_deals`' innovation came out *larger*.
- **Under Form F** (§3.2), the stall slows every stage. `qualified_deals`,
  `proposals_sent`, `negotiations`, `deals_won` and `deals_lost` each fall
  below what their parent predicts, from the same week. Five innovations, one
  cause, and no node in the tree that is that cause. Form R puts the cause in
  the tree as `deal_exit_rate`, which is why it is preferred where the
  pipeline is the question.

The best fix for a common cause is to declare it, and the accumulation
identity does that for the commonest kind in a business tree. The rest of
this section is for the common causes that are not declared.

### 4.3 Cause groups

A **cause group** is a set of nodes whose innovations the engine believes are
one event. It is a disclosure on the ranking, in the spirit of S4's
collinearity bands: the group's total is well determined when the split
inside it is not.

**Formation.** Candidates are nodes that clear the evidence gate of innovation
RCA §4.3. Two kinds of grouping, kept apart on the payload as `basis`:

- **Structural.** Known at load, from declarations: the members of one
  accumulation identity and the state statistics of the same stock (§5.2's
  `diagnostic_of`), and rates sharing a denominator. These group whenever two
  members both clear the gate.
- **Coincident.** Found in the window: two gated nodes, neither of which the
  other's declared path explains, with overlapping onset posteriors (say a
  posterior probability of at least 0.8 that their onsets are within one
  period of each other) and same-signed departures, or opposite-signed where
  the author's `interpretation` (§5.2) says they move oppositely under one
  mechanism.

I do **not** propose grouping on the within-window correlation of
innovations. A six-week window gives six pairs of numbers, and a correlation
on six points says almost nothing; the onset coincidence uses the same data
better. Correlation is useful in the *fit* history instead: if two nodes'
one-step errors co-move through history (a posterior on their correlation
that excludes zero), the tree has a standing missing edge or common parent.
That is an authoring warning about the tree, like S4's, and it belongs on
the fit, not the incident.

**The group's contribution: the Owen value.** Owen (1977) extended Shapley to
players partitioned into unions: each union's total is its Shapley value in
the game played between unions, and members split it inside. That is exactly
the shape needed. The group's total is "remove all of these innovations
together", which is well identified because it does not depend on how they
interact with each other. The within-group split exists and is reported, and
like a `high` collinearity split it is labeled as soft: when two innovations
are the same latent shock seen twice, which of them "did it" is not a fact.
Innovation RCA §4.4 already prefers exact Shapley over the gated nodes; the
Owen value over the same nodes costs no more.

**Order within a group**, each with its reason on the payload
(`order_basis`):

1. Onset, where the posteriors separate. Earlier is closer to the mechanism.
2. Kind: a rate or an inflow before the stock or state statistic that
   accumulates it (§4.4).
3. The author's declarations: a node declared `diagnostic_of` another never
   leads its group.

Groups are ranked against each other by their totals. Inside a group there is
no score, only an order and its reason, because a score would invite reading
the within-group split as measured.

### 4.4 Rates and inflows before stocks, with the claim narrowed

The brief proposes a principle: root causes are usually changes in rates or
exogenous inflows, and stocks accumulate them. That is the founding
observation of system dynamics (Forrester, 1961; Sterman, 2000): a stock
changes only through its flows, and policies act on rates. I agree with it,
and I would use it more narrowly than as a ranking factor.

With an accumulation declared, the principle stops being a heuristic and
becomes arithmetic. A stock's innovation under its identity is exactly "stock
that appeared or disappeared outside the declared flows": a write-off, a
migration, a reclassification, a data fault. A capacity cut is a legitimate
stock root, and it shows up as exactly that, a stock innovation with the
flows unchanged. Nothing needs down-weighting.

Without an accumulation, a stock's innovation mixes its flows' surprises with
its own. A numeric penalty on stocks in the global ranking would be a
multiplier with no estimand, which is what S12 already says is wrong with
`ranked_causes`. So: use kind to order members **within** a cause group,
where the reason can be stated ("the stock accumulates the rate"), and use it
as authoring guidance ("declare the accumulation"). Do not use it across
groups.

### 4.5 This is not causal discovery

Discovery stays off the roadmap. Nothing here adds, removes or reverses an
edge. Groups annotate which surprises are likely one event, and precedence
tests declared edges only. Where a group points at a missing node or edge,
the payload says so in words and the author decides, the same posture as S4
and the white paper's §3.2 #13. A latent-factor model over innovations (the
"deconfounder" line of Wang & Blei, 2019, and its critics) would estimate the
missing driver. It is out, both as modeling scope and because a latent driver
the engine invents is a finding the tree's author never asserted.

## 5. Context for the analyst and the LLM

The ranked list is half of an RCA. The other half is the sentence someone
writes from it. The output should carry what that sentence needs and say
what it must not claim.

### 5.1 Payload additions

Sketch, for review. Field names are proposals.

```json
{
  "cause_groups": [
    {
      "members": ["deal_exit_rate", "open_deals"],
      "basis": "structural",
      "contribution": {"estimate": "…", "ci_95": ["…", "…"], "share_of_departure": "…"},
      "order": ["deal_exit_rate", "open_deals"],
      "order_basis": ["onset", "kind: rate before the stock it drains"],
      "split_status": "soft",
      "check": "open_deals rose while leads held and deal_exit_rate fell: the pipeline grew because deals stopped leaving."
    }
  ],
  "nodes": {
    "pipeline_age_days": {
      "time": {
        "kind": "rate",
        "role": "diagnostic_of: open_deals",
        "onset": {"median": "2025-05-19", "ci_80": ["2025-05-12", "2025-06-02"], "status": "ok"},
        "path": [{"from": "2025-05-05", "to": "2025-05-25", "direction": "down"},
                 {"from": "2025-05-26", "to": "2025-06-15", "direction": "up"}],
        "still_moving": {"prob": 0.97},
        "onset_before_window": {"prob": 0.02},
        "interpretation": "Up: the deals still open have been open longer."
      }
    }
  }
}
```

The numbers above are placeholders and must not be read as results. Every
field with a probability carries the existing censoring rule, and an onset
with no credible break is `status: "no_onset"`, not the window's first date.

### 5.2 What the author declares

- **`interpretation:`** per node, one or two sentences: what up means, what
  down means, which way is the mechanism. It is the tree author's own words,
  passed to the narrator as data and length-capped. It is not `direction`,
  which says only which way is good news.
- **`diagnostic_of: <node>`** on a state statistic such as
  `pipeline_age_days`. Today a leaf is outside the RCA's scope entirely,
  since scope is the target's ancestors, so making age a leaf would remove
  it from the answer Devon wants it in. `diagnostic_of` brings it back as
  context: its onset, path and interpretation are reported beside the node it
  describes, it joins that node's structural group, and it never leads the
  group or receives attribution. It replaces the bookkeeping edge.

### 5.3 Discriminating checks

Each group gets one generated sentence that separates the explanations an
analyst would otherwise have to rule out by hand. It is built from a template
keyed to declared structure and filled from numbers on the payload, never
written freely. Examples:

| Structure | Pattern in the payload | Check |
|---|---|---|
| Accumulation, Form R | inflow path's share small, exit-rate path's share large | "The stock grew because items stopped leaving, not because more arrived." |
| Accumulation, Form R | inflow path dominant, exit rate flat | "The stock grew because more arrived; time in the system did not change." |
| Accumulation, any | residual innovation large, paths small | "The stock changed outside its declared flows: a write-off, migration or data fault." |
| Rate with a denominator | rate's within-slice change vs mix (existing slice output) | the existing `within` / `mix` wording |
| Group, coincident | members with no declared connection | "These moved together and nothing in the tree connects them. A shared cause is likely and is not in the tree." |

Each sentence states its evidence and its intervals beside it, and is
withheld when either path's share has no interval.

### 5.4 `how_to_read` for MCP

`rca_how_to_read` already notes that "the static guide is already at its
token ceiling", and appends node-specific lines only when they apply. The new
clauses follow that pattern: each fires only on a payload that carries the
field. Draft wording:

- On `cause_groups`: "Members of one cause group are likely one event. Quote
  the group's contribution and interval as the finding. The split between
  members is soft: do not rank them against each other by share. Name the
  first member as the lead, and give `order_basis` as the reason."
- On an accumulation node: "This stock is an identity of its flows. Its
  `momentum` is what it would have done with its flows unchanged and is
  nobody's fault. Explain its departure through the paths, and narrate the
  stock's own innovation only as change outside the declared flows."
- On `path` with more than one direction: "This node changed direction inside
  the window. Do not narrate its window mean alone; give both phases with
  dates."
- On `still_moving`: "This node was still moving when the window ended. Its
  number understates the incident; say so, and say when a re-run would
  capture it."
- On `onset_before_window`: "This node's departure probably began before the
  analysis window. Its numbers understate it, because the fit saw the start
  of the incident."
- On `diagnostic_of`: "A diagnostic describes another node. Use its
  interpretation to explain, never as a cause."

### 5.5 Rendering

Rule 5 applies directly. A non-monotone node drawn with one arrow from its
window mean is a correct payload rendered dishonestly: age at −0.9% would
render as "flat, slightly down" in the middle of a 60% slowdown. The canvas
needs a two-phase glyph for a sign change, a "still moving" mark, an onset
date only where one was found, and a group outline whose total is drawn and
whose members are not ranked by bar length. The fifth rule has no test, so
whoever builds this opens the UI on `legal_backlog` and looks.

## 6. What changed from the starting outline

For Devon's review, the places this document departs from the brief:

1. **Form R is the recommended answer to the motivating case, not the cause
   group.** The brief treats `open_deals` and `pipeline_age_days` as siblings
   to be grouped and ordered. In the tree as authored they are a parent and
   child joined by a bookkeeping edge that actively inflates `open_deals`'
   innovation (§4.2). Declaring the accumulation with an exit rate removes
   `open_deals` as a candidate root and puts the specific cause in the tree.
2. **Pipeline age is not the specific early answer.** It is specific in the
   long run and late and non-monotone in the window, for a structural reason
   (mean age is length-biased, §3.4). The exit rate, or its reciprocal the
   implied cycle time, is both early and specific. Age becomes a
   `diagnostic_of` companion that explains, rather than a cause.
3. **The carried-in term is a component, not a player** (§3.3), and in
   innovation mode it mostly disappears.
4. **Shapley over time is over paths, not periods.** Per-period players break
   rule 4 and buy a convention nobody would defend. The accrual curve answers
   "when" exactly.
5. **Onset comes from one-step errors, not from innovation RCA's per-period
   errors**, which accumulate (§3.6).
6. **Distributed lags stay behind the lag scan**, and the geometric kernel is
   for unmeasured stocks only; a measured stock gets the identity (§3.5).
7. **"Rates and inflows first" orders within a group only.** As a global
   ranking factor it would be a multiplier with no estimand (§4.4).
8. **No grouping on within-window innovation correlation.** Too few periods;
   onset coincidence instead, and historical correlation as a tree warning
   (§4.3).
9. **The Little's-law node as tested cannot be a root.** As a formula child
   of `open_deals` and `closed_deals` it is derived, so innovation RCA gives
   it zero innovation and the current ranking never reaches it from
   `open_pipeline_value`. It is early and specific as a description; to be a
   cause it has to sit upstream, which is Form R.

## 7. What to measure

On the fake_companies world sets, with ground truth from each world's
`ground_truth.json`. "Group top-1" means the planted mechanism's node leads
the first-ranked cause group.

| World | Scenario | What it tests | Accept when |
|---|---|---|---|
| Meridian | `legal_backlog` | Form R; age as diagnostic; still-moving flag | group top-1 is the exit rate (or implied cycle time) in every seed; `open_deals` residual innovation below the gate; age carries a sign change and `still_moving` over the declared window; exit-rate onset interval covers 2025-05-05 |
| Meridian | `spring_inbound_miss` | the discriminating check in the other direction | the inflow path dominates `open_deals`' departure and the check reads "fewer arrived" |
| Meridian | `stage_events_sync_gap`, `deals_closed_at_nulls` | identity residual as a data verdict | the accumulation residual's innovation clears the gate with the flows quiet, in a seed where the planted fault touches the pipeline counts |
| Meridian | `legal_backlog` under Form F | coincident cause group | the stage flows form one group with overlapping onsets; the group's total interval excludes zero |
| Bristlecone | Summit Mart destock | Form F on inventory, units conversion | the shipments path dominates `trade_inventory_build`'s departure with POS flat |
| Alpenglow | all planted | pure accumulation on `customer_base`, no regression | identity closes at load; existing Q1–Q4 scores unchanged |
| White Cube | stories A–D | no regression; churn as an exit rate | innovation RCA §6's eight runs keep the root first; story B's root is still `customer_churn_rate` with `active_subscriptions` under Form R |
| All four | null worlds | false groups and false flags | coincident groups and still-moving flags on clean windows at or below the evidence gate's own null rate |

Two measurements come before any code:

- **The sign of pipeline age** over the declared window, per seed. §1.1's
  two accounts disagree on it.
- **Whether Meridian's identity closes.** `open_deals[t] − open_deals[t−1]`
  against `leads[t] − closed_deals[t]`, per week, on the generated duckdb.
  Week boundaries (creation date versus close date versus week-end snapshot)
  may leave a standing residual. If it is large, Form R's exit rate inherits
  it.

## 8. Plan

Phases in dependency order. Costs are rough engineering sizes, not promises.

| Phase | What | Depends on | Cost | Main risk |
|---|---|---|---|---|
| 0 | The two measurements in §7, and the toy of Appendix A extended to stage structure | nothing | a day | the identity does not close on Meridian, which would move Form R behind a data fix |
| 1 | Accumulation Form F: parser, load-time verification, residual fit, window-over-window decomposition with momentum, accrual curve | nothing | medium | authoring friction (units, period-end stocks) on real trees. **Built 2026-11-30**, except the accrual curve (§3.3) |
| 2 | Accumulation Form R and its steady state in what-if, with time to equilibrium | phase 1 | medium | ~~the exit rate needs a series~~ settled (§9 Q2): the engine derives it, from declared outflows or implied from the stock. **Built 2026-11-30 with phase 1.** |
| 3 | `interpretation`, `diagnostic_of`, and the context fields that need no fit: path, sign change, still moving (window-over-window) | phase 1 for groups; none for the rest | small | rendering honesty (§5.5) |
| 4 | Accumulation in innovation mode | innovation RCA build order steps 2 to 3 | small once innovation mode exists | none new |
| 5 | Onset posteriors from one-step errors; precedence on declared edges; onset-before-window flag; suggested windows | innovation RCA; shares machinery with 3.10 | medium | detection delay mistaken for precedence; the S15 search problem if suggestions are not recorded |
| 6 | Cause groups with the Owen value, ordering, discriminating checks, `how_to_read` clauses | phases 4 and 5; innovation RCA's evidence gate | medium | false groups on noisy nodes; the gate's calibration (innovation RCA §6.1) is the limit |
| 7 | Lag scan, then the geometric kernel if it fires on a real tree | nothing; independent | medium | trend and decay compete on growing series |

Phases 1 to 3 help the current engine on their own: the accumulation
identity sharpens window-over-window RCA, and the context fields need no new
fit. That ordering also gives the evaluation a Meridian result before
innovation mode lands.

## 9. Open questions for Devon

### Decisions, 2026-11-30

Devon answered questions 1 and 2, and scoped the build to phases 1 and 2.

**Q1, Form F, Form R, or both: both.** Form F as
`accumulates: {inflows: [...], outflows: [...]}`, Form R as
`accumulates: {inflows: [...], exit_rate: <name>}`. Built together, since the
parser, verification and decomposition are one piece of work with a different
replay per form. The when-to-use guidance is in `docs/model.md` ("Which form to
use"): Form F when the outflows are measured and the separate flows are the
answers (new against churned subscriptions); Form R when the mechanism is a
duration or a hazard (deals sitting longer, inventory turning slower) and one
specific root is wanted; neither when the stock is not a period-end level.

**Q2, where the exit rate's series comes from: the engine derives it, and
authors write no SQL for it.** This reverses my lean toward a provider binding.
How it is derived:

- **From declared outflows, when the author gives them**: `accumulates:
  {inflows, exit_rate, outflows}` derives `h[t] = Σ outflows[t] / S[t−1]`.
  The identity then keeps a residual, `S[t] − S[t−1](1 − h[t]) − Σ inflows[t]`
  (which equals Form F's), so it stays checkable at load and its departure is
  a measured `unexplained` in RCA.
- **Otherwise implied from the stock and its inflows**:
  `h[t] = (S[t−1] + Σ inflows[t] − S[t]) / S[t−1]`. This closes the identity
  by construction, so **the stock has no residual of its own**: its
  `unexplained` is zero and labelled `definitional`, and what would have been
  the residual, a write-off, a migration, a reclassification, a data fault,
  lands in `h` instead. A write-off of 200 deals reads as a one-week spike in
  deals leaving; Meridian's `stage_events_sync_gap` would read as deals
  leaving. The load check names every period where the implied `h` leaves
  `[0, 1]` (the stock grew by more than its inflows, or more left than was
  open), which catches large faults and not small ones. The guidance is to
  declare `outflows` whenever they are measured, and Meridian has them
  (`closed_deals`).

The derived exit rate is a **node in the DAG**, named as the author gives it in
`exit_rate:`; a name that collides with a declared metric is refused, as is two
stocks sharing one. It is `kind: rate` with the stock as its denominator **read
one period back** (`GrainedData.denominator_lag_of`), so its window value is
`Σ out / Σ S[t−1]`, and it is undefined (never filled) where `S[t−1] = 0` and
at the first loaded period; S21 fits through such a period. In the graph it is
exogenous: a parent of the stock with no parents of its own. Outflows, in Form
R, are what `h` is computed from, not parents of the stock, because `h · S[t−1]`
already is the outflow.

**Can the exit rate take parents? Not yet, refused by name.** A regression of
the exit rate on a driver (staffing, a policy) is coherent: `h` is a series like
any other, and a probabilistic node with a derived target would fit it. It is
refused for the first version for two reasons. The derived node's declaration
would need a place to live (`exit_rate: {name, parents, priors}`), and the
claim Form R makes, that the exit rate is exogenous to the stock, is the claim
that makes it a root; with parents, the root moves up and the ranking change
below would need to follow it. A tree that needs it today measures its own exit
rate, regresses it on its drivers, and models the stock as a regression on it.

**Scope decisions.** Rebuilding the fake_companies Meridian tree with Form R
comes after this, as a separate step; S26 was tested on its own seeded worlds
(Appendix A.1's toy, in `tests/synthetic.py`). Group scoring and cause groups
(phase 6), onset (phase 5), distributed lags, `interpretation` and
`diagnostic_of` are out of scope.

**Found during the build: an ancestor could never outrank its child.** The
fake_companies phase-0 runs showed `ranked_causes` scoring a node by everything
its parents explain, so an implied-cycle-time parent of `open_deals` with the
largest contribution and an interval clear of zero ranked below `open_deals`
every time. Under Form R that would put the stock above the exit rate that
moved it, which defeats §4.4. An accumulating stock is therefore scored on what
its paths leave to it, `score × (1 − Σ path hop weights)`: its momentum and
residual. On the seeded stall, with a child target, the exit rate ranks 0.95
and `open_deals` 0.03. The general double count (every intermediate node) is
not fixed and belongs with S12 and phase 6.

**Also found: Meridian's identity closes exactly** (phase 0's second
measurement, done in fake_companies, 2026-11-30): `open_deals[t] −
open_deals[t−1] = leads[t] − closed_deals[t]` at day and week grain in every
null and rate-anomaly world, breaking only under the two data-quality
anomalies (`deals_closed_at_nulls`, up to +61 a week for about ten weeks;
`stage_events_sync_gap`, +163 to +194 in one week). The realized exit rate is
about 0.6 a week in null worlds and about 0.34 under the stall. So Form R with
`outflows: [closed_deals]` is the Meridian shape, and its residual is a
data-quality signal, as §3.2 hoped.

### Open

1. ~~**Form F, Form R, or both?**~~ Both; decided above.
2. ~~**Where does the exit rate's series come from?**~~ The engine derives
   it; decided above.
3. **What should the evaluation count as truth for `legal_backlog`?** The
   smoke run's manifest names `sales_cycle_days`; the cycle branch re-roots
   at `pipeline_age_days`. Under this design the planted mechanism maps to
   the exit rate or the implied cycle time, with age as its diagnostic. And
   should "accepts several roots" become "scores the group", so that a lax
   grader does not hide a ranking problem?
4. **Is the toy's age dip robust?** It needs fast exits inside the arrival
   week. Meridian's lead stage is about four days, so it should be, but §7's
   per-seed measurement decides it.
5. **Distributed-lag syntax.** `{center, width}` was reserved for a fixed
   kernel. Is a learned geometric kernel `{kernel: geometric}`, and does the
   reservation stand?
6. **Owen value or single-node contributions with a group total row?** The
   first is exact and costs the same as innovation RCA §4.4's preferred
   Shapley; the second is simpler to read.
7. **Does `diagnostic_of` justify widening RCA scope beyond ancestors?** It is
   the first thing that would put a non-ancestor in a run.
8. **Thresholds.** The 0.8 onset-coincidence probability and the "last third"
   of the window are placeholders. They should be set from the null worlds,
   not from the planted ones.

## 10. Proposed roadmap changes

For Devon's decision; not applied. IDs are suggestions.

| Row | Proposal |
|---|---|
| New S row (S26) | **Accumulation identities**: `accumulates:` on a stock, Form F then Form R, verified at load, residual fitted, window-over-window decomposition into momentum and per-path Shapley, accrual curve. Four of four canonical trees work around its absence (§3.2). **Accepted and built 2026-11-30** (both forms together, the accrual curve deferred; roadmap S26). |
| New S row (S27) | **Onset posteriors** from one-step-ahead prediction errors; precedence checked on declared edges only; onset-before-window flag. Shares machinery with 3.10 step 2. |
| New S row (S28) | **Cause groups**: structural and coincident, Owen-value totals with soft within-group split, ordering with stated basis. Extends S4 from parents to innovations; partially addresses white paper §3.2 #13 by naming when the declared graph is missing a common cause. |
| New 3.x row | **Time context for the narrator**: `interpretation`, `diagnostic_of`, path and sign change, still moving, discriminating checks, conditional `how_to_read` clauses, and the UI glyphs rule 5 requires. |
| 2.6 (white paper) / what-if | Steady state of an accumulating stock (Little's law) and time to equilibrium on the payload; refuse a pure accumulation. **Built with S26** (every Form F stock is refused, not only a pure accumulation: with no exit rate, none has a steady state). |
| Lag scan (rca_lag_assessment §3) | Give it a row ahead of any distributed-lag work, which follows only if `flag_distributed` fires on a real tree. Geometric kernel only; for unmeasured stocks. |
| Localization benchmark (innovation RCA §8) | Add group top-1 and the §7 table's acceptance criteria. |

## References

- Adams, R. P. & MacKay, D. J. C. (2007). Bayesian online changepoint detection. arXiv:0710.3742.
- Broadbent, S. (1979). One way TV advertisements work. *Journal of the Market Research Society* 21(3).
- Budhathoki, K., Minorics, L., Blöbaum, P. & Janzing, D. (2022). Causal structure-based root cause analysis of outliers. *ICML*.
- de Jong, P. & Penzer, J. (1998). Diagnosing shocks in time series. *JASA* 93(442).
- Dean, T. & Kanazawa, K. (1989). A model for reasoning about persistence and causation. *Computational Intelligence* 5(2).
- Durbin, J. & Koopman, S. J. (2012). *Time Series Analysis by State Space Methods*, 2nd ed. Oxford.
- Forrester, J. W. (1961). *Industrial Dynamics*. MIT Press.
- Granger, C. W. J. (1969). Investigating causal relations by econometric models and cross-spectral methods. *Econometrica* 37(3).
- Harvey, A. C. (1989). *Forecasting, Structural Time Series Models and the Kalman Filter*. Cambridge.
- Harvey, A. C. & Koopman, S. J. (1992). Diagnostic checking of unobserved-components time series models. *Journal of Business & Economic Statistics* 10(4).
- Jin, Y., Wang, Y., Sun, Y., Chan, D. & Koehler, J. (2017). Bayesian methods for media mix modeling with carryover and shape effects. Google technical report.
- Koyck, L. M. (1954). *Distributed Lags and Investment Analysis*. North-Holland.
- Little, J. D. C. (1961). A proof for the queuing formula L = λW. *Operations Research* 9(3).
- Little, J. D. C. (2011). Little's law as viewed on its 50th anniversary. *Operations Research* 59(3).
- Murphy, K. P. (2002). *Dynamic Bayesian Networks: Representation, Inference and Learning*. PhD thesis, UC Berkeley.
- Owen, G. (1977). Values of games with a priori unions. In *Essays in Mathematical Economics and Game Theory*, Springer.
- Pearl, J. (2009). *Causality*, 2nd ed. Cambridge.
- Sterman, J. D. (2000). *Business Dynamics: Systems Thinking and Modeling for a Complex World*. McGraw-Hill.
- Wang, Y. & Blei, D. M. (2019). The blessings of multiple causes. *JASA* 114(528).

## Appendix A. The toy models

Both are plain numpy and pandas, deterministic, and run in under a second.
They are here so the numbers in §1.2 and §3.3 can be reproduced and argued
with.

### A.1 A two-class pipeline under a stall

```python
import numpy as np, pandas as pd

W, on, off = 60, 40, 46          # weeks; the stall covers weeks 40..45
lam = 50.0                       # arrivals a week
classes = [(0.5, 0.7), (0.5, 0.15)]   # (share of arrivals, weekly exit probability)
maxage = 300
openc = [np.zeros(maxage) for _ in classes]
rows = []
for t in range(W):
    stretch = 1.6 if on <= t < off else 1.0
    s_prev = sum(o.sum() for o in openc)
    exits = 0.0
    for k, (share, p) in enumerate(classes):
        o = np.r_[lam * share, openc[k][:-1]]   # everyone ages a week; arrivals at age 0
        ex = o * (p / stretch)                   # arrivals can exit in their first week
        exits += ex.sum()
        openc[k] = o - ex
    s = sum(o.sum() for o in openc)
    age = sum((o * np.arange(maxage)).sum() for o in openc) / s
    rows.append((t, s, exits, age, exits / s_prev if s_prev else np.nan))
d = pd.DataFrame(rows, columns=["t", "open", "exits", "mean_age", "exit_rate"]).set_index("t")
d["open_over_exits"] = d.open / d.exits
base = d.loc[32:39].mean()
print((d.loc[38:54] / base - 1).round(3))
print((d.loc[40:45].mean() / base - 1).round(3))
```

### A.2 The tent identity, and the two treatments of the starting level

```python
import itertools, numpy as np
from math import factorial

rng = np.random.default_rng(0)
m, n = 8, 6; T = m + n

# Tent identity: a stock's window-mean gap is a weighted sum of net flows.
N = rng.normal(20, 3, T) - rng.normal(18, 3, T)
S = 100.0 + np.cumsum(N)
w = np.r_[np.arange(m) / m, (n - np.arange(n)) / n]
assert np.isclose(S[m:].mean() - S[:m].mean(), (w * N).sum())

# Form R: S[t] = S[t-1](1 - h[t]) + I[t]; the exit rate falls 0.20 -> 0.14.
h_act = np.r_[np.full(m, 0.20), np.full(n, 0.14)]
I_act = np.full(T, 20.0) + rng.normal(0, 1, T)
h_ref, I_ref, S0 = h_act[:m].mean(), I_act[:m].mean(), 80.0

def gap(s0, I, h):
    s, out = s0, []
    for t in range(T):
        s = s * (1 - h[t]) + I[t]; out.append(s)
    out = np.array(out); return out[m:].mean() - out[:m].mean()

def shapley(players, v):
    k = len(players); phi = {}
    for p in players:
        others = [q for q in players if q != p]; phi[p] = 0.0
        for r in range(k):
            for c in itertools.combinations(others, r):
                wt = factorial(r) * factorial(k - 1 - r) / factorial(k)
                phi[p] += wt * (v(set(c) | {p}) - v(set(c)))
    return phi

flat = lambda x: np.full(T, x)
# Option 1: the starting level is a player, its baseline the equilibrium I_ref / h_ref.
act = {"S0": S0, "I": I_act, "h": h_act}
base = {"S0": I_ref / h_ref, "I": flat(I_ref), "h": flat(h_ref)}
v1 = lambda c: gap(*[(act if p in c else base)[p] for p in ("S0", "I", "h")])
print("option 1", shapley(["S0", "I", "h"], v1))
# Option 2: the starting level is a fact; momentum is a component.
momentum = gap(S0, flat(I_ref), flat(h_ref))
v2 = lambda c: gap(S0, I_act if "I" in c else flat(I_ref), h_act if "h" in c else flat(h_ref)) - momentum
print("option 2 momentum", momentum, shapley(["I", "h"], v2))
```

---

*This document is written and maintained by an AI agent (Claude), with human oversight.*
