# The MCP server

The server exposes the engine to AI assistants over
[MCP](https://modelcontextprotocol.io) at `http://127.0.0.1:9090/mcp`
(streamable HTTP, started automatically by `serve`). An assistant connected to
it answers "why was revenue down last week?" by running a real RCA, with
Shapley attributions, credible intervals, and the honest `unexplained`
remainder, instead of guessing. "What if we raise marketing spend 10%?" runs
through the what-if engine and comes back with a posterior.

## The six tools

| Tool | Backed by | Description |
|------|-----------|-------------|
| `list_trees` | `/trees` | Every tree this server holds, with its load state and goal where one is declared. For a question aimed at one part of the business rather than the whole |
| `get_tree` | `/meta` + `/dag` | Metric DAG, grains, kinds, declared dimensions, and the loaded data window. Assistants call this first |
| `explain_metric` | `/metrics/{name}` | One metric's definition, neighbors, recent series, and fit status |
| `run_rca` | `/rca/{name}` | Full root-cause analysis between two windows |
| `slice_metric` | `/rca/{name}/slices` | Localize a metric's gap within a declared dimension (geo, plan, app version). The follow-up to `run_rca`: the tree says which metric, the slice says which segment |
| `run_whatif` | `/simulate` | Do-operator what-if scenario with posterior deltas |

Every tool takes an optional `tree` argument naming which tree to work in
(omit it for the default tree), so an assistant can call `list_trees`, find
the tree that models the area in question, and stay in it. `report_url`
carries `#tree=` so the link keeps naming that tree.

## What the responses carry

Analysis responses are compacted for token economy (rounded floats,
decompositions dropped) and carry two extra fields. `how_to_read` holds the
interpretation rules from [docs/model.md](model.md): what `unexplained` means,
why `share_of_gap` can exceed 100%, ADVI vs NUTS. It exists so the narrating
model states caveats instead of flattening them. Its first rule after the
causal-hypothesis one is to quote `reference_window` and `analysis_window`
beside any figure, and to say when `reference_defaulted` is true — a result
without both windows cannot be re-run, and the reference is the input the
headline is most sensitive to. `report_url` is a deep link
that replays the exact analysis in the UI; the engine is seeded, so the link
reproduces the numbers.

Warnings survive compaction. A fit whose learned direction contradicts the
tree's declared `expected_signs` arrives with its `sign_warnings`, a
mostly-zero series with its `likelihood_warnings`, a withheld interval with
its `ci_status`, a node whose fit left a constant parent out with its
`dropped_parents` (and `how_to_read` gains one line per such node — "attribution
for X excludes Y because Y did not vary over the fit window" — because a
parent missing from `contributions` otherwise reads as one that scored zero;
`explain_metric` reports the same `fitted_parents` / `dropped_parents` on the
fit it describes), a node with declared interventions with its `interventions`
list — each entry's `estimate`, `ci_95`, `ci_status`, `window_delta` and, for a
`learn_from: window` one, its `claim` — and `dropped_interventions` for any the
fit could not size, with `fit_extended_for` naming the interventions that pushed
the node's fit through the analysis window (roadmap S24; `how_to_read` carries a
static clause on what an intervention is — a term in the gap that is neither a
parent nor model structure, and not in `ranked_causes` — and one line per node
where a `claim`, an `indicator_unchanged` zero or a dropped intervention changes
what may be said; the static clause also says an intervention's `ci_95` is the
step size's posterior alone, with no window resampling in it, so its width is
not comparable with a contribution's, and names the three `ci_status` values
that null one; `get_tree` and `explain_metric` list the declarations), and a
node whose parents move together with its
`collinearity_status` and `collinearity_warnings`. That last one is the
warning most specific to how an assistant reads a tree: it says the node's
per-parent `contributions` are a split the data does not determine, so the
flagged parents are one cause and ranking them against each other invents a
finding. A node whose fitted model cannot reproduce its own history arrives
with `ppc_status` and `ppc_warnings`, which answer a question the bare
`fit_quality` bit cannot: whether `suspect` means the sampler struggled (re-run
it) or the model is wrong for the metric (no re-run helps). `how_to_read`
spells that out, and `explain_metric` carries the same
three fields on the fit it reports. A node fitted with the opt-in
approximation arrives with its PSIS k̂ *and* k̂'s own Monte-Carlo standard
error (`khat_se`), plus `khat_borderline` where the two together cannot say
which band the fit is in — a compaction that dropped the error would leave an
agent narrating an estimate as a fact. And every `run_rca` result carries
`reference_sensitivity` (roadmap S23) — whether the top cause and the gap's
direction survive moving the reference window to a neighbouring block — with
its `alternatives` intact, because a verdict of `unstable` without the block
that changed the answer leaves the agent nothing to say about *what* changed;
`how_to_read` adds that `gap_range` is a sensitivity band, never an interval.
A node fitted *through* undefined periods (roadmap S21: a rate whose
denominator was zero in some weeks, or a parent with no value there) arrives
with `fit_observed_periods` beside `fit_periods` and its
`unobserved_warnings`. `fit_observed_periods` is present only when the two
differ. `how_to_read` gains one line per such node telling the agent to quote
the observed count, not the window length, as the evidence behind the node's
coefficients. `explain_metric` carries the fit's `fit_window` (with
`n_observed`) and the same warning.
Its `compared` list says what the verdict is about: `["gap_sign"]` alone means
the published run ranked no cause, so a `stable` there speaks for the gap's
direction and must not be narrated as a top cause surviving.

A `slice_metric` result carries `rollup` — which side folded the values outside
`top_k` into `__other__`, the data source's query (`where: sql`, with
`n_distinct` and `n_folded`) or the engine after a whole fetch (`where:
client`, with the `reason`). Its `how_to_read` says the one thing an assistant
needs about it: the numbers are the same either way, so `where` and `reason`
are plumbing and never a caveat on the result.

`get_tree` carries `short_series` when, and only when, some metric falls
short of its grain's reach at either end (`{grain: {trailing | leading:
{reach, short: {metric: {ends | starts, periods}}}}}`, the same shape as
[`GET /meta`](api-reference.md#get-meta)). Since per-metric windows (#112) a
short series bounds only the analyses that read it, so this is the answer to
"why does `run_rca` on *this* target refuse a window that ends last week
when `date_end` says so" — the metric named is a source to widen or repair,
not a finding about the business, and the key is omitted rather than empty
on an aligned tree so there is never an empty disclosure to interpret. Each
metric's own `data_through` sits beside it in `metrics`. `sparse_fills` follows the
same rule: present only when a `sparse: true` metric had periods with no
source row filled with zero by that declaration (`{metric: {first_row,
last_row, leading, interior, trailing, whole_window, filled}}`), so an
assistant narrating a quiet tail knows those zeros are the tree's statement
that nothing happened, not observations.

An **accumulating stock** (roadmap S26; a stock that declares
[`accumulates`](yaml-reference.md#accumulation-stocks-that-change-only-through-their-flows))
arrives from `run_rca` with `attribution_method: "accumulation"`,
`components.momentum`, a `path` on each contribution (`inflow`, `outflow` or
`exit_rate`) and an `accumulation` block (its form, how the exit rate was
derived, the opening level it was replayed from, the replayed gap and, in Form
R, the Little's-law equilibrium per window; the per-path baselines are dropped
in compaction). `how_to_read` gains one line per such node: momentum is what
the stock would have done anyway and is never a cause, the departure is
explained through the paths, and `unexplained` is change outside the declared
flows, or zero by construction when the exit rate was implied (then any such
change is inside the exit rate). `get_tree` and `explain_metric` carry the
stock's `accumulates` (`form`, `inflows`, `outflows`, `exit_rate`,
`exit_rate_source`) and the engine-added exit rate's `exit_rate_of`. A
`run_whatif` node for a Form R stock carries `steady_state` (both equilibria and
`periods_to_95pct`), and `how_to_read` gains a line telling the agent to quote
how long the stock takes to settle beside the delta; a scenario through a Form F
stock is refused by name, since it has no steady state.

A `run_whatif` node keeps **both** honesty flags, because they ask for
different narration. `extrapolation: true` means the scenario leaves the range
the fit was learned over — speculative, still worth pricing. `non_physical:
true` means the value cannot exist: the tree declares a bound it breaks (a
[`share`](yaml-reference.md#grains) outside `[0, 1]`) or the metric
has never been negative and this scenario made it so. The sentence for each is
in `warnings`. A node carrying the second one has no number worth quoting, and
`how_to_read` says so.

### When a tool refuses

A refusal is part of the contract, not a dead end. Ask for a metric that
isn't in the tree, a dimension it doesn't declare, a window outside the
loaded data, or an RCA on a tree with no data provider, and the tool comes
back with `isError` and a message naming the offending value and — where
there is one — the remedy. Against the bundled example trees — the first from
the mock-provider tree, the second from the cold-start one:

```
Error executing tool explain_metric: Metric 'reveneu' not found.
Known metrics: average_order_value, daily_sessions, order_count, revenue

Error executing tool run_rca: This tree declares no data provider (cold start
mode); this tool needs time-series data. run_whatif works — it simulates over
the tree's declared beliefs.
```

That is written for an assistant to act on: correct the name, switch tools,
move the window. An error is only useful to a model if it says what to do
next, so the tools raise these as *anticipated* failures, which is what makes
the SDK hand the text to the caller rather than keeping it in the server log.
Genuine bugs are the other case and stay deliberately terse — `Error
executing tool run_rca` with the traceback in the server's log, because there
is nothing there for an assistant to fix.

**A tool refuses exactly what the HTTP route refuses, in the same words.**
Whatever `POST /rca`, `/simulate` or `/rca/{name}/slices` would answer with a
422 — a window with no whole period at a metric's grain, a parent whose series
does not overlap its child's, a node with too little history, a sampler that
failed, a sliced query the data source rejected — the matching tool returns as
an anticipated failure carrying the same sentence. (Through v0.2.0 the tools
recognized fewer error classes than the routes, so some of these arrived as
the bare `Error executing tool run_whatif`.) A failed sliced query names the
metric and the dimension and includes the data source's own message.

**One refusal is about the moment, not the request.** Engine work cannot be
interrupted, so when a client gives up on a long `run_rca` the analysis keeps
running on the server until it finishes. A call that arrives on the same tree
meanwhile, from any client or from the HTTP API (where it is a 409), is
refused rather than started beside it:

```
Error executing tool run_rca: Tree 'revenue' is still finishing an analysis
whose caller went away (engine threads cannot be cancelled). Retry in a
moment, once it completes. Nothing was run for this call; the same call will
work once the earlier analysis finishes.
```

The retry is cheap when it lands: the abandoned run's fits are cached, so the
repeated call is the fast path.

## Connecting

Four paths, ordered by how little the person connecting should have to know.

**Someone deployed breakdown for you (the no-setup path).** Add it as a
custom connector: in Claude, Settings → Connectors → **Add custom
connector**, paste the server's URL (`https://your-host/mcp`), done. No file
edits, nothing installed. Two constraints, because connectors run from
Anthropic's cloud rather than your machine: the server must be reachable on
the public internet (this path cannot reach `127.0.0.1`), and if it sets
`BREAKDOWN_API_TOKEN`, the token has to be entered as a request header when
the connector is added. On Team and Enterprise plans an org admin does that
once (`static_headers`, in beta as of August 2026: header name
`Authorization`, value `Bearer <token>`) and everyone else just clicks
Connect.

**Claude Desktop, when the connector path doesn't fit.** For a server on
localhost, or a token on a plan with no org admin to hold it, install the
extension: download `breakdown.mcpb` from the [latest
release](https://github.com/PolycultureResearch/breakdown/releases/latest),
double-click it, and fill in the two fields it asks for (server URL, and the
token if there is one). Claude Desktop runs it with its own built-in Node;
nothing else gets installed. The bundle lives in
[`packaging/mcpb/`](../packaging/mcpb/).

**Claude Code.** One line, plus the header if the server is gated:

```bash
claude mcp add --transport http breakdown http://127.0.0.1:9090/mcp
# gated server:
claude mcp add --transport http breakdown https://your-host/mcp \
  --header "Authorization: Bearer <token>"
```

**Any other MCP client, by hand.** The stdio bridge the extension automates,
in `claude_desktop_config.json` form (requires Node on the machine):

```json
{
  "mcpServers": {
    "breakdown": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:9090/mcp"]
    }
  }
}
```

## A worked session

An exchange of this shape, against the [White Cube demo
instance](https://white-cube-demo.fly.dev/ui/): a synthetic B2C subscription
business whose anomalies were planted on purpose, so the answer below is
checkable against ground truth. The figures are executed, not remembered.
Every number comes from real tool calls over the MCP wire protocol against
the committed demo snapshots, and
[`tests/test_docs_examples.py`](https://github.com/PolycultureResearch/breakdown/blob/main/tests/test_docs_examples.py)
re-runs the session on every CI run and fails if any of them drifts. The
narration is written prose. It shows how the payload is meant to be read, not
a captured model response.

**Prompt:** *"We shipped an onboarding revamp on August 4, 2025. Did it work,
and can you tell why?"*

The assistant calls `get_tree`, then `run_rca` on `new_mrr` over adjacent
four-week windows around the ship date (reference 2025-07-07 to 2025-08-03,
analysis 2025-08-11 to 2025-09-07), then `explain_metric` on the driver the
RCA names.

> It worked, and the tree can say why, which is the rarer half.
>
> New MRR rose from $1,057 to $1,332 per week, up 26.0%, in the four weeks
> after the ship date against the four weeks before. `unexplained` on that
> node is zero to thirteen decimal places. `new_mrr = new_subscriptions ×
> new_arpu` is an identity, the decomposition is exact, and the count did the
> work: new subscriptions are up 31.1%. Their own identity reports every door
> into a paid plan, including the one that pulled the other way. Trial
> conversions carry 114.5% of the gain, measured over a window shifted back
> one week because the seven-day trial is modeled as a lag. Reactivations
> fell and carry -21.7%. Direct conversions carry 7.2%.
>
> Volume or quality: trials started rose 15.5%, so the business is growing
> underneath, but conversion did more of the work. On `trial_conversions`,
> the conversion rate carries 69.7% of the gap against volume's 30.3%. The
> rate itself jumped from 20.4% to 28.6% of each weekly cohort, up 40.2%.
>
> Why: the conversion rate has two learned drivers, the ones a subscription
> team argues about in every retro. Did trialists activate (upload their
> first work), and how many days did they use the trial. Both moved.
> Activation went from 53.5% to 72.7% of each cohort, up 35.9%; days active
> from 1.31 to 2.32, up 76.1%. The fitted attribution hands about 70% of the
> conversion gap to activation, with an interval clear of zero (roughly 0.02
> to 0.10 points of conversion) and P(direction) 0.998. In the tree-wide
> ranking, activation outranks trial volume itself.
>
> Now the part worth reading out loud. The second driver, days active,
> carries a little over a third, with an interval that straddles zero and
> P(direction) about 0.9.
> The two measures move together, since an activated trialist is an active
> one, so the data pins their combined effect much harder than the split
> between them. The tool says exactly that instead of manufacturing
> precision: sure of the sum, honest about the split.
>
> Context from `explain_metric`: activation averaged 55.5% over the loaded
> 112 weeks, ranging 41.9% to 77.3%. The post-ship window sits at 72.7%,
> near the top of the whole series. This was not a normal month.
>
> Two things this analysis cannot tell you. It cannot say the *revamp*
> caused the activation lift: the tree starts at activation, so anything
> upstream of it, the revamp included, is outside the model. What it
> establishes is the chain from activation through conversion to MRR, with
> the uncertainty stated at each hop. And the windows are deliberately
> adjacent: White Cube is growing fast, and a reference pushed further back
> would fold that growth into the comparison and flatter the revamp.
>
> Interactive report: `https://white-cube-demo.fly.dev/ui/#tree=white_cube_tree&rca=new_mrr&reference_start=2025-07-07&reference_end=2025-08-03&analysis_start=2025-08-11&analysis_end=2025-09-07`

Every figure comes from a field in a tool response, and the hedges are the
payload's own, applied where each one bites. The line between exact and
fitted is the payload's line: `unexplained` reads 0.0 on the two identity
nodes and small-but-`measured` on the fitted conversion node (about 7% of
that node's own gap), so the narration calls the MRR split arithmetic and the
activation split an estimate. The days-active hedge follows the interval, and
the interval is wide because the tree declared two drivers that ride the same
underlying engagement. `docs/model.md` warns that a split between collinear
parents is softer than their sum, and the narration repeats the warning where
it applies instead of quoting both shares with equal confidence. The closing
caveat is `how_to_read`'s first rule, that the tree is the analyst's causal
hypothesis, stated at the top of the causal chain where it actually bites,
rather than appended as a disclaimer. The link replays the analysis in the
live demo; the engine is seeded, so the numbers match.

### More prompts worth trying

Two more sessions we ran while writing this page, left unpinned but worth
reproducing by hand:

- *"Churn jumped this spring. Is it members disengaging, and which customers
  is it?"* The RCA on `customer_churn_rate` clears the engagement theory
  (a −6.7% contribution: member activity moved *up* that spring, so under the
  edge's declared negative sign it pulls against the gap rather than
  explaining it, and the interval crosses zero at P(direction) 0.81) and
  leaves 72% of the gap in `unexplained`. On a one-parent node that is the
  finding, not a failure — the tree has one declared explanation here, it
  checked it, and most of the move is not it. Those numbers come from NUTS,
  the default. Re-run the same question with the fast approximation and it
  reports −4.2% and puts **102%** of the gap in `unexplained`, because
  mean-field collapses the latent trend's contribution to almost nothing —
  its PSIS k̂ on that node is 1.26, which is what says so. The plan slice
  names the professional tier.
  The country slice on the rate returns `localization: "long_tail"` — the
  concentration sits in the `__other__` roll-up rather than in any named
  country, so the answer is "the tail moved; raise this dimension's `top_k`
  to see inside it", never a country. Cross-check the dollars-side country
  slice, which declines to localize at all, before concluding anything about
  geography.
- *"We can fund one thing next quarter: a retention push we believe cuts
  churn 20%, or 30% more marketing spend. Which is worth more?"*
  `run_whatif` prices the spend lever higher (+$345 against +$161 per week)
  but attaches eight extrapolation warnings, because spend and everything
  downstream of it would sit above anything in the loaded history, while the
  churn lever's number is exact arithmetic conditional on the assumed cut.
  Neither tool call tells you whether the retention push can actually
  deliver its 20%. That assumption is yours, and the response says so.

## Securing it

`/mcp` runs whole analyses, so exposing it off loopback without a gate hands
anyone who finds the URL your tree and its data. Set `BREAKDOWN_API_TOKEN`
and `/mcp` requires `Authorization: Bearer <token>`. That one variable gates
this endpoint and no other route, which is the case it was built for (on the
routes it leaves open it hides the query text, raw load errors and `/health`'s
metric names from callers who do not present it). Because every MCP caller has
presented the token whenever one is set, the tools carry what those routes
withhold: `list_trees` shows a failed tree's own error message, and a failed
`slice_metric` the data source's. See
[Authentication](deploying.md#authentication) for gating the rest of the API
too.

**Connecting behind the token.** Register the server as `https://your-host/mcp`
or `https://your-host/mcp/`; both reach the transport directly, with no
redirect between them. (Through v0.2.0 the bare form answered `307` to `/mcp/`,
and curl and several HTTP stacks drop `Authorization` on a redirect by design,
so the handshake failed with a 401 that looked like a bad token — #116.) A
request the gate refuses gets `401` with `WWW-Authenticate: Bearer
realm="breakdown"` and a JSON `detail` that says which of two things happened:
*no Authorization header reached the server* — the header was never sent, or
something between the client and the server stripped it — or *the bearer token
presented does not match*, in which case the challenge also carries
`error="invalid_token"`. Claude Code renders any 401 on `/mcp` as "Needs
authentication"; the body is where the distinction is.

## Notes

The first `run_rca`/`run_whatif` on a tree fits models on demand with **NUTS**
(exact MCMC — see [`docs/model.md`](model.md) for why the fast approximation
is not the default) and can take a few minutes on a wide or day-grain tree;
fits are cached and shared with the UI. There is deliberately no
fast-approximation switch on the MCP tools: an agent asked to narrate numbers
would reach for it whenever a call felt slow, and it cannot see the k̂
consequence until it has already narrated. The HTTP routes
(`POST /rca/{name}?inference_method=advi`, and the same on `/simulate` and
`/analyze/{name}`) carry that switch, driven by a human who can see what it
costs. The cache resets
when `--reload` restarts the process. Set `BREAKDOWN_PUBLIC_URL` if the
server is reached at anything other than `http://127.0.0.1:<port>` so
`report_url` links resolve.

---

*This document is written and maintained by an AI agent (Claude), with human oversight.*
