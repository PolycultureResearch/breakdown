import asyncio
import datetime
import hmac
import json
import logging
import math
import os
import threading
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Annotated, Any, Dict, List, MutableMapping, Optional, Tuple

import pandas as pd
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator
from starlette.datastructures import State

from breakdown import __version__
from breakdown.api.trees import (
    MAX_CACHED_TRACES,
    EngineBusy,
    SliceQueryFailed,
    TraceStore,
    TreeState,
    WarmGate,
    discover_trees,
    guarded,
    parse_tree,
    refusal_message,
    resolve_default,
)
from breakdown.data_fetch import (
    SliceNotSupported,
    SliceSelection,
    provider_query_name,
)
from breakdown.engine.model import (
    FIT_RANDOM_SEED,
    NUTS_CHAINS,
    NUTS_DRAWS,
    NUTS_TUNE,
    cached_fit_is_usable,
    fit_metric,
    fit_window_record,
    summarize_trace,
    warm_inference_imports,
)
from breakdown.engine.rca import (
    fit_rca_node,
    resolve_reference_window,
    run_rca,
    shapley_attribution,
)
from breakdown.engine.simulate import ScenarioRequest, run_scenario, validate_cold_start
from breakdown.engine.slices import entity_flows, slice_attribution
from breakdown.engine.warm import plan_warm_fits
from breakdown.grains import next_start, snap_window
from breakdown.loading import (
    build_fetcher,
    fetch_all_metrics,
    wrap_snapshots,
)
from breakdown.mcp.server import mcp

logger = logging.getLogger(__name__)

# The data routes. Mounted twice at the bottom of this module — bare and under
# `/trees/{tree_id}` — so a tree is addressed by path and the old paths keep
# working as aliases for the default tree.
router = APIRouter()

# Package-relative so the wheel install works the same as a repo checkout;
# static/ and examples/ ship inside the `breakdown` package.
DEFAULT_TREE_PATH = str(files("breakdown").joinpath("examples/jaffle_shop_tree.yml"))
DEFAULT_START_DATE = "2024-01-01"
DEFAULT_END_DATE = "2024-04-09"


# Why a provider has no query to show. Stated per provider rather than as one
# vague message, because "there is no SQL" and "we never see the SQL" are
# different facts about how much the user can verify.
_NO_PROVENANCE = {
    "mock": "The mock provider synthesizes data from the tree; no query is run.",
    "none": "Cold-start trees declare beliefs and fetch nothing.",
    "local": (
        "The local provider asks MetricFlow for a metric by name; MetricFlow "
        "plans and runs the SQL, and never returns it."
    ),
    "cloud": (
        "The dbt Cloud Semantic Layer plans and runs the query server-side; the "
        "API returns results, not SQL."
    ),
}


def _validate_date(value: str, label: str) -> str:
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise RuntimeError(f"{label} must be a valid YYYY-MM-DD date, got '{value}'")
    return value


def _iso_date(value: Optional[str]) -> Optional[str]:
    """Reject anything that is not a real YYYY-MM-DD date, at the boundary.

    `str` is not a date type, and the engine's `pd.Timestamp(value)` is not a
    validator: `pd.Timestamp("")` is `NaT`, which satisfies the annotation,
    survives every `if value is None` guard and reaches `snap_window`, where
    `NaT.normalize()` is an `AttributeError` — a 500 for any client that
    submits a cleared date field. `"banana"` raised `ValueError` and became a
    correct 422; the empty string took the other path, which is the whole
    defect. Two routes already ran exactly this check inline (`/analyze`'s
    `fit_end`, `/rca/{name}/slices`' four dates) and their neighbours did not,
    so it is one annotated type now and every date parameter carries it.

    Raising `ValueError` here is what makes it a 422: FastAPI validates query
    parameters through pydantic, so this lands in the request-validation error
    response like a type mismatch would, rather than as an exception from the
    handler body.
    """
    if value is None:  # an omitted optional date, not a bad one
        return None
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"must be a valid YYYY-MM-DD date, got '{value}'")
    return value


# The two date parameter shapes. Every date-taking route uses one of them —
# `tests/test_project_invariants.py` enumerates the routes and checks it.
#
# Each site writes `Annotated[IsoDate, Query(description=...)]` rather than
# `IsoDate = Query(...)`: FastAPI rebuilds the field from a `Query` passed as
# the *default value* and drops the `Annotated` metadata with it, so the
# validator would silently never run. Nested `Annotated` flattens, so putting
# the `Query` inside keeps both.
IsoDate = Annotated[str, AfterValidator(_iso_date)]
OptionalIsoDate = Annotated[Optional[str], AfterValidator(_iso_date)]


# Live progress for the two long calls, keyed by a client-supplied run id.
# Bounded like `traces` for the same reason: a client that navigates away
# mid-run never sends the request that would clean its entry up, and on the
# public demo that is every visitor. Entries are tiny, so the cap is generous.
MAX_PROGRESS_ENTRIES = 64


def _unprocessable(exc: Exception) -> HTTPException:
    """The 422 for an engine or provider refusal; a crash is re-raised as it was.

    `except (ValueError, RuntimeError)` was written out at each analysis route
    (roadmap C38), which is how one of them (`/rca/{name}/slices`) kept the
    older `except ValueError` and `/analyze/{name}` kept none at all, and why
    PyMC's `ParallelSamplingError` — neither class — escaped every one of them
    as a 500 (grill 2026-10-05 M7, L3). The judgement is
    `trees.refusal_message`, shared with the MCP tools; each route now says
    `except Exception as e: raise _unprocessable(e)` and cannot disagree with
    its neighbour about what a refusal is.

    Anything that is not a refusal comes back out unchanged: an
    `HTTPException` a guard raised, `EngineBusy` on its way to the 409
    handler, or a genuine crash on its way to a 500 and the log.
    """
    detail = refusal_message(exc)
    if detail is None:
        raise exc
    return HTTPException(status_code=422, detail=detail)


def _progress_reporter(state, run_id: Optional[str], stage: str):
    """Register `run_id` and return a callback the engine can report through.

    Returns None when the client didn't ask for progress, which is also what
    every non-UI caller (curl, MCP, the tests) does — so the engine runs on its
    no-callback path and behaves exactly as it did before.

    The callback runs on the worker thread while `GET /progress` reads the same
    dict from the event loop. It **replaces** the entry rather than mutating it,
    so a reader sees either the old update or the new one, never a half-written
    dict — which is all the consistency a progress display needs.
    """
    if not run_id:
        return None
    # Entries are popped when their run completes, so everything present is a
    # *live* run — and the old eviction (`pop(next(iter(...)))`) therefore
    # always killed one mid-flight, whose poller then read "finished or never
    # started" while it kept executing (grill L5). Full means refuse: the
    # run proceeds without a progress channel, which is what every non-UI
    # caller gets anyway, and the log says why.
    if len(state.progress) >= MAX_PROGRESS_ENTRIES:
        logger.warning(
            "progress registry full (%d live runs): run %s proceeds without a progress channel",
            MAX_PROGRESS_ENTRIES,
            run_id,
        )
        return None
    state.progress[run_id] = {"stage": stage}

    def report(update: Dict[str, Any]) -> None:
        # Membership-guarded: after a cancelled request's `finally` pops this
        # run, its orphaned thread (roadmap C41) keeps reporting — an
        # unguarded write would resurrect the entry as a zombie that nothing
        # ever pops again.
        if run_id in state.progress:
            state.progress[run_id] = update

    return report


def _tree(request: Request) -> TreeState:
    """The `TreeState` a request addresses: the named tree, else the default.

    The id is read from the request's own path params rather than a handler
    argument, so one router serves both mount points: every data route is
    registered twice, once under `/trees/{tree_id}` and once bare. The bare
    path is what keeps existing deep links, the README's curl examples, the MCP
    tools and the test suite working unchanged."""
    state = request.app.state
    trees = state.trees
    tree_id = request.path_params.get("tree_id")
    if not trees:
        # Nothing was discovered at all — a 503 with the reason, not a 404
        # that reads as "you asked for the wrong tree". The reason quotes the
        # `--tree` path, so it follows the same gate as a tree's `load_error`.
        reason = _startup_error_text(request, state.startup_error, state.startup_error_kind)
        raise HTTPException(
            status_code=503,
            detail=f"breakdown started without a metric tree: {reason} "
            "Check the --tree path and restart.",
        )
    tid = tree_id or state.default_tree
    tree = trees.get(tid)
    if tree is None:
        raise HTTPException(
            status_code=404,
            detail=f"No tree '{tid}'. Known trees: {', '.join(sorted(trees))}.",
        )
    return tree


async def _loaded_tree(request: Request) -> TreeState:
    """The addressed tree, with its data fetched if this is the first request
    that needs it."""
    tree = _tree(request)
    await _ensure_loaded(tree)
    return tree


async def _ensure_loaded(tree: TreeState) -> None:
    """Fetch a tree's data on first use, at most once.

    Under the tree's own lock and off the event loop, with the double check
    inside it: two viewers opening the same cold tree at the same moment must
    not both fetch. `loading` is what the index shows meanwhile — and a tree
    that failed to load has a `load_error` rather than being retried on every
    request, which would hammer a down warehouse once per click."""
    if tree.loaded or tree.load_error is not None:
        return
    async with tree.lock:
        if tree.loaded or tree.load_error is not None:
            return
        tree.loading = True
        try:
            await asyncio.to_thread(load_tree, tree)
        finally:
            tree.loading = False
    _start_earliest_discovery(tree)
    _start_warm(tree)


def _sees_protected(request: Request) -> bool:
    """Whether this caller may read what `BREAKDOWN_API_TOKEN` protects.

    **The one predicate behind every redaction in this file** — the `sql` /
    `bind` blocks of a definition, a tree's raw `load_error`, the driver's
    message on a failed slice query, and the metric names on the routes auth
    leaves open. True when no token is configured (the laptop default: there
    is nothing to protect anything *with*, and every route behaves as it did
    before a token existed) or when the request presents it.

    It was written inline in `GET /dag` and nowhere else, which is how
    `GET /metrics/{name}` came to hand out the same `bind` block `/dag` had
    just nulled, and how every data route's 503 came to carry the generated
    SQL and the absolute tree path that C43 had scrubbed from `/health`
    (grill 2026-10-05 H6). A new field that is infrastructure rather than
    modelling asks this function; it does not re-derive the condition.

    Under `BREAKDOWN_REQUIRE_AUTH` the middleware has already refused an
    unauthenticated caller on every route but the open ones, so there this
    only ever answers False on `/health` and `/manifest`.
    """
    token = os.environ.get("BREAKDOWN_API_TOKEN")
    return not token or _presents_token(request, token)


# What a caller who may not read the raw error is told instead: the stable
# classification `/health` already publishes (roadmap C43), worded for one
# tree rather than for "the default tree". Never the exception text.
_REDACTED_LOAD_ERROR = {
    "parse_error": "the tree's YAML failed to parse",
    "data_load_error": (
        "the tree parsed but its data failed to load (a provider credential, an "
        "unreachable source, a bad window, or a query the source refused)"
    ),
    "auth_config_error": (
        "authentication is misconfigured: BREAKDOWN_REQUIRE_AUTH is set without BREAKDOWN_API_TOKEN"
    ),
    "discovery_error": "no metric tree could be discovered at the configured --tree path",
    None: "startup failed",
}
_REDACTED_LOAD_ERROR_WHERE = (
    "The full diagnostic is in the server log, and in this response for a "
    "request that presents BREAKDOWN_API_TOKEN."
)


def _redacted_error(kind: Optional[str]) -> str:
    """The classification of a startup or load error, in a sentence."""
    summary = _REDACTED_LOAD_ERROR.get(kind, _REDACTED_LOAD_ERROR[None])
    return f"{kind or 'error'}: {summary}. {_REDACTED_LOAD_ERROR_WHERE}"


def _load_error_text(tree: TreeState, reveal: bool) -> Optional[str]:
    """A tree's `load_error` as a caller may read it; None when there is none.

    The raw text is a driver's or the parser's own message — on a failed load
    it quotes the generated SQL fragment and names the file it could not
    read — so a caller who may not see `sql`/`bind` (`reveal` False) gets the
    classification and a sentence saying where the rest is.
    """
    if tree.load_error is None:
        return None
    return tree.load_error if reveal else _redacted_error(tree.load_error_kind)


def _startup_error_text(request: Request, text: Optional[str], kind: Optional[str]) -> str:
    """The process-level startup error (auth, discovery) on the same terms."""
    if _sees_protected(request) or kind == "auth_config_error":
        # The auth sentence is our own constant and names no path or secret;
        # it is also the one an unauthenticated operator most needs verbatim.
        return f"{text}."
    return _redacted_error(kind)


def _require_ready(tree: TreeState, request: Request) -> None:
    """503 on data endpoints while a tree is serving degraded (its parse or
    its data load failed).

    The detail carries the original error for a caller who may read it, and
    its classification otherwise (`_load_error_text`). This 503 is on every
    data route, all of them open in token-only mode, and for a release it
    carried the raw driver error — generated SQL and the server's absolute
    path to the tree — past the token that hides the same SQL on `/dag`.
    """
    if tree.load_error is not None:
        reveal = _sees_protected(request)
        raise HTTPException(
            status_code=503,
            detail=f"Tree '{tree.id}' started without data: "
            f"{_load_error_text(tree, reveal).rstrip('.')}. "
            f"Run `breakdown doctor --tree {tree.path if reveal else '<path>'}` to diagnose.",
        )


def _require_data(tree: TreeState, request: Request) -> None:
    """422 on time-series endpoints for a cold-start tree (`provider: none`).
    A stated mode, not an error: the tree deliberately has no data, so
    analyses that consume history cannot exist — only /simulate can."""
    _require_ready(tree, request)
    if tree.data is None:
        raise HTTPException(
            status_code=422,
            detail=f"Tree '{tree.id}' declares no data provider (cold start mode); "
            "this endpoint needs time-series data. What-if simulation over "
            "the declared beliefs is available at POST /simulate.",
        )


def _remember_fit(traces: MutableMapping, key, fit) -> None:
    """Publish a fit into the shared cache, bounded and never downgrading.

    Two viewers share one process and one cache, so a fit that one of them
    requests is a fit the other may be shown. `/analyze` exposes
    `inference_method` and `draws` while the cache key carries neither, so a
    cheap 50-draw ADVI run would otherwise silently replace a NUTS fit that a
    previous RCA had already paid for. Ordering fits by quality — NUTS over
    ADVI, then by draw count — keeps the deliberate "confirm this with NUTS"
    upgrade working while blocking the accidental downgrade (C8).

    The trailing eviction is a backstop for a plain dict: a tree's `traces` is
    a `TraceView` onto the process-wide `TraceStore`, which caps *across* trees
    on every write (256 per tree would be 256 x N InferenceData objects) and
    caps by total bytes rather than entry count, because one entry's size
    scales with the loaded window.
    """
    existing = traces.get(key)
    if existing is not None and _fit_rank(existing) > _fit_rank(fit):
        return
    traces[key] = fit
    while len(traces) > MAX_CACHED_TRACES:
        traces.pop(next(iter(traces)))


def _fit_rank(fit) -> Tuple[int, int]:
    """(method quality, draws) — NUTS is exact MCMC, ADVI an approximation."""
    method = getattr(fit, "inference_method", "advi")
    draws = 0
    try:
        draws = int(fit.trace.posterior.sizes.get("draw", 0))
    except Exception:  # pragma: no cover - a trace without a posterior dim
        pass
    return (1 if method == "nuts" else 0, draws)


def _fit_summary(fit) -> Dict[str, Dict[str, Optional[float]]]:
    """The JSON-safe posterior summary for one fit, computed at most once.

    `az.summary` is the one heavy engine call `/metrics/{name}` makes, and it
    scales with `draws`: 1.1s on an 830-day ADVI trace with 1000 draws, and the
    UI's box goes to 5000. Nothing memoized it, so it was paid on *every* GET —
    and `clearRCA` in app.js re-fetches every fitted metric after wiping its
    own cache, which issues N of these back to back.

    The trace is immutable once fitted, so the answer is too: cache it on the
    `FitResult` itself, where it is collected with the fit it describes rather
    than outliving it in a side table. Callers run this via `asyncio.to_thread`
    — even memoized, it must not be the thing that decides whether /health
    answers.
    """
    cached = getattr(fit, "summary_json", None)
    if cached is not None:
        return cached
    # NaN/inf (e.g. r_hat on single-chain ADVI traces) are not valid JSON
    summary = {
        col: {k: (float(v) if math.isfinite(v) else None) for k, v in vals.items()}
        for col, vals in summarize_trace(fit.trace).to_dict().items()
    }
    try:
        fit.summary_json = summary
    except AttributeError:  # pragma: no cover - a slotted/frozen fit object
        pass
    return summary


def _pick_fit(traces: Dict[Tuple[str, Optional[str]], Any], name: str):
    """Best cached fit to summarize for a metric: prefer the full-window fit,
    else the one with the latest fit_end, else None."""
    if (name, None) in traces:
        return traces[(name, None)]
    # Snapshot before filtering: `run_rca` inserts into this dict from a worker
    # thread, and `.items()` is a live view (C8). Same race as /meta's.
    dated = [(fit_end, fit) for (n, fit_end), fit in list(traces.items()) if n == name]
    if not dated:
        return None
    return max(dated, key=lambda item: item[0])[1]


# Attributes that live on a `TreeState` and are aliased onto `app.state` for
# the default tree. `progress`, `trees`, `default_tree` and `trace_store` are
# genuinely app-wide and are not in here.
_TREE_ATTRS = frozenset(
    {
        "parser",
        "fetcher",
        "data",
        "traces",
        "slice_cache",
        "flow_cache",
        "lock",
        "earliest",
        "earliest_task",
        "loaded",
    }
)


class BreakdownState(State):
    """`app.state`, with the default tree's own state aliased onto it.

    The unprefixed routes are aliases for the default tree (§6.3), and so is
    `app.state`: `app.state.data` *is* `app.state.trees[default].data`, for
    reads and writes alike. That is not politeness — it is what keeps the MCP
    server, the README's examples and the whole test suite addressing the same
    attributes they always have while the routes underneath them work against
    one `TreeState` among many.

    `startup_error` is the one composite. It reads "can the default tree
    serve?", which is three different failures: `auth_error` when the auth
    variables are configured in a combination that would fail open,
    `discovery_error` when `--tree` named nothing loadable (no tree exists to
    hang it on), and the default tree's own `load_error` otherwise. The auth
    one comes first because it is the one the operator must fix before
    anything else the process says about itself matters.
    """

    def _default_tree(self):
        state = self._state
        trees = state.get("trees")
        if not trees:
            return None
        return trees.get(state.get("default_tree"))

    def __getattr__(self, key):
        if key in _TREE_ATTRS:
            tree = self._default_tree()
            if tree is not None:
                return getattr(tree, key)
        if key == "startup_error":
            tree = self._default_tree()
            return (
                self._state.get("auth_error")
                or self._state.get("discovery_error")
                or (tree.load_error if tree is not None else None)
            )
        if key == "startup_error_kind":
            tree = self._default_tree()
            if self._state.get("auth_error"):
                return "auth_config_error"
            if self._state.get("discovery_error"):
                return "discovery_error"
            if tree is not None and tree.load_error is not None:
                return tree.load_error_kind or "data_load_error"
            return None
        return super().__getattr__(key)

    def __setattr__(self, key, value):
        tree = self._default_tree() if key in _TREE_ATTRS or key == "startup_error" else None
        if tree is not None:
            setattr(tree, "load_error" if key == "startup_error" else key, value)
            return
        if key == "startup_error":
            key = "discovery_error"
        super().__setattr__(key, value)


class _McpMount:
    """ASGI shim for the MCP transport. The SDK's session manager is
    single-use per instance, but a process can run the lifespan more than
    once (tests open several TestClients), so each startup builds a fresh
    transport app and points the mounted shim at it."""

    def __init__(self):
        self.asgi = None

    def rebuild(self):
        # Stateless + plain-JSON: tools carry no per-session state, clients
        # survive --reload restarts, and the transport stays curlable. The
        # default transport security admits localhost hosts only — correct
        # for a loopback-bound server, but a non-loopback bind (`serve
        # --host 0.0.0.0`, containers) is reached under arbitrary Host
        # headers, so DNS-rebinding protection must come off there.
        security = None
        if os.environ.get("BREAKDOWN_HOST", "127.0.0.1") not in ("127.0.0.1", "localhost"):
            from mcp.server.transport_security import TransportSecuritySettings

            security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        self.asgi = mcp.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            transport_security=security,
        )

    async def __call__(self, scope, receive, send):
        await self.asgi(scope, receive, send)


_mcp_mount = _McpMount()


class _McpTrailingSlash:
    """`POST /mcp` and `POST /mcp/` are the same endpoint, with no redirect
    between them.

    Starlette's `Mount("/mcp")` matches only `/mcp/...`, so a bare `/mcp` fell
    through to the router's `redirect_slashes` fallback: a 307 to `/mcp/`.
    Correct for a browser; a trap for an MCP client behind a bearer token,
    because curl and several HTTP stacks drop `Authorization` on a redirect
    by design, so the redirected request arrived with no token and the
    handshake failed with a 401 that blamed the token rather than the URL
    (#116). Rewriting the one exact path here, ahead of routing, reaches the
    transport directly; `/mcphony` and `/mcp/anything` are left alone, and
    the router's redirect stays on for every other route. Pure ASGI rather
    than `@app.middleware("http")` so it costs a dict copy, not a
    `BaseHTTPMiddleware` task."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == scope.get("root_path", "") + "/mcp":
            scope = dict(scope, path=scope["path"] + "/")
            if "raw_path" in scope:
                scope["raw_path"] = scope["raw_path"] + b"/"
        await self.app(scope, receive, send)


def _window() -> Tuple[str, str]:
    """The loaded data window, validated. One `--start-date`/`--end-date` pair
    for the process, N trees over it."""
    start_date = _validate_date(
        os.environ.get("BREAKDOWN_START_DATE", DEFAULT_START_DATE), "start date"
    )
    end_date = _validate_date(os.environ.get("BREAKDOWN_END_DATE", DEFAULT_END_DATE), "end date")
    if end_date < start_date:
        raise RuntimeError(f"end date '{end_date}' is before start date '{start_date}'")
    return start_date, end_date


def load_tree(tree: TreeState) -> None:
    """Build one tree's fetcher and fetch every metric. Blocking — callers run
    it off the event loop, holding that tree's lock.

    Failure-soft, per tree: a bad token or an unreachable warehouse sets
    `load_error` and that tree serves 503s while the process — and every other
    tree — keeps running. A container never crash-loops on a bad credential,
    and per-metric diagnosis stays `doctor.py`'s job.
    """
    if tree.parser is None:  # parse failed at boot; there is nothing to load
        return
    provider_cfg = tree.parser.config.provider
    try:
        if provider_cfg.type == "none":
            # Cold-start tree: nothing is fetched and `data` stays None — a
            # stated mode, not a degraded load. Missing declarations would
            # otherwise surface one 422 at a time on /simulate, so check
            # readiness here and fail loudly with the full list.
            problems = validate_cold_start(tree.parser.dag)
            if problems:
                raise RuntimeError(
                    "tree declares no data provider but is not cold-start "
                    "ready: " + "; ".join(problems)
                )
            logger.info(
                "tree '%s' ready (cold start): %s metrics=%d — no data provider, "
                "serving what-if over declared beliefs",
                tree.id,
                tree.path,
                len(tree.parser.config.metrics),
            )
        else:
            start_date, end_date = _window()
            fetcher = build_fetcher(
                provider_cfg, tree.parser.dag, tree.parser.config.metrics, tree_path=tree.path
            )
            fetcher = wrap_snapshots(
                fetcher, provider_cfg.type, tree.path, slice_span=(start_date, end_date)
            )
            data = fetch_all_metrics(tree.parser, fetcher, provider_cfg.type, start_date, end_date)
            tree.fetcher = fetcher
            tree.data = data
            logger.info(
                "tree '%s' loaded: %s provider=%s window=[%s, %s] rows=%s",
                tree.id,
                tree.path,
                provider_cfg.type,
                start_date,
                end_date,
                ", ".join(f"{g}:{len(f)}" for g, f in data.frames.items()),
            )
        tree.loaded = True
    except Exception as e:
        tree.load_error = f"{type(e).__name__}: {e}"
        tree.load_error_kind = "data_load_error"
        logger.error(
            "Data load failed for tree '%s' (%s); serving degraded. "
            "Run `breakdown doctor --tree %s` to diagnose. %s",
            tree.id,
            tree.path,
            tree.path,
            e,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    tree_path = os.environ.get("BREAKDOWN_TREE", DEFAULT_TREE_PATH)
    # Per-tree state (parser, fetcher, data, caches, lock) lives on TreeState;
    # `app.state.<attr>` still reads and writes the **default** tree's, which
    # is what keeps every existing caller working (see `BreakdownState`).
    app.state.trees: Dict[str, TreeState] = {}
    app.state.default_tree = ""
    # Fitted models for every tree, capped process-wide: 256 per tree would be
    # 256 x N InferenceData objects, each holding every posterior draw. The cap
    # is a byte budget (BREAKDOWN_MAX_TRACE_BYTES) with the entry count as a
    # backstop — an entry's size scales with the loaded window, so a count
    # alone bounds nothing.
    app.state.trace_store = TraceStore()
    # The other process-wide bound: one background warm fit at a time across
    # every tree, and the flag that stops the warm at shutdown (`WarmGate`).
    # Rebuilt per lifespan, like the store, and because its asyncio lock
    # belongs to this run's event loop.
    app.state.warm_gate = WarmGate()
    # A *discovery* failure (`--tree` pointing at nothing) has no tree to hang
    # itself on, so it stays global; a per-tree parse or load failure lands on
    # that tree's `load_error`, and `app.state.startup_error` reads the default
    # tree's. Either way the app still serves — /health carries the error, data
    # endpoints return 503, and the UI shows a banner pointing at `breakdown
    # doctor` — rather than a container crash-looping with no way to see why.
    app.state.discovery_error = None
    # An auth configuration that would fail open (see `_auth_config_error`).
    # The middleware refuses every non-open route with a 503 while this is set,
    # so the process does not serve data; it is recorded and logged here, and
    # read by `startup_error`, so `/health` and the UI banner say *why* rather
    # than leaving an operator staring at 503s. Same degraded-startup
    # discipline as a bad provider credential: loud, diagnosable, not a
    # crash-loop with the reason only in a log that scrolled past.
    app.state.auth_error = _auth_config_error()
    if app.state.auth_error:
        logger.error("Refusing to serve data routes: %s", app.state.auth_error)
    # The *other* fail-open combination was silent (roadmap C42, grill M5):
    # `_auth_config_error` refuses REQUIRE_AUTH-without-a-token with a 503 and
    # the loud line above, while a non-loopback bind with no token at all —
    # the Dockerfile's default CMD — served /mcp (which runs run_rca and
    # run_whatif and returns the whole tree) to anything that could reach the
    # port, with Host validation off, and logged nothing. Same file, opposite
    # policy, no stated reason. It stays permitted — `docker run` works out of
    # the box by decision (2026-08-30) — but never silently: this is the one
    # unmissable line an operator gets before exposing the port.
    _host = os.environ.get("BREAKDOWN_HOST", "127.0.0.1")
    if _host not in ("127.0.0.1", "localhost") and not os.environ.get("BREAKDOWN_API_TOKEN"):
        logger.error(
            "Serving on %s with no BREAKDOWN_API_TOKEN: every route, including "
            "/mcp (which runs analyses and returns the whole tree, with "
            "DNS-rebinding protection off for non-loopback binds), is open to "
            "anything that can reach this port. Set BREAKDOWN_API_TOKEN before "
            "exposing it beyond a trusted network; see docs/deploying.md.",
            _host,
        )
    # run_id -> the latest progress update from an in-flight RCA or simulation.
    # Written from the worker thread, read by GET /progress. **Not** tree
    # state: run ids are already unique, and a poller shouldn't need to know
    # which tree it is watching. See `_progress_reporter`.
    app.state.progress: Dict[str, Dict[str, Any]] = {}

    try:
        trees = discover_trees(tree_path)
        for tree in trees.values():
            tree.traces = app.state.trace_store.view(tree.id)
            parse_tree(tree)
        app.state.trees = trees
        app.state.default_tree = resolve_default(
            trees, os.environ.get("BREAKDOWN_DEFAULT_TREE") or None
        )
    except Exception as e:
        app.state.discovery_error = f"{type(e).__name__}: {e}"
        logger.error(
            "No metric tree could be discovered at %s; serving degraded. %s",
            tree_path,
            e,
        )

    # Boot parses every tree's YAML (cheap, no I/O beyond the file) and fetches
    # none, so `GET /trees` is a complete, instant index without touching a
    # warehouse. Eight trees in a dbt repo is eight sets of warehouse
    # round-trips, and paying for the seven nobody opened is the difference
    # between a tool that starts in three seconds and one that starts in three
    # minutes. `_eager_trees` names the exceptions.
    for tree in _eager_trees(app):
        await asyncio.to_thread(load_tree, tree)
        _start_earliest_discovery(tree)
        _start_warm(tree)
    # PyMC/ArviZ/PyTensor are deferred out of `engine.model`'s module scope so
    # the port binds without paying for them (~27s on a shared-CPU VM, which is
    # what made Fly's proxy 503 the first visitor after an idle period). That
    # only moves the cost unless someone absorbs it, so absorb it here: a
    # daemon thread, started after the data load, importing while the operator
    # is still looking at the page. `fit_metric` re-imports from `sys.modules`
    # either way, so a slow or failed warm-up costs correctness nothing.
    threading.Thread(target=warm_inference_imports, name="warm-inference", daemon=True).start()

    # The MCP sub-app's own lifespan never runs under a Starlette mount, so
    # its session manager must be driven from here.
    _mcp_mount.rebuild()
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        # Flag first, then cancel: a warm between two fits reads the flag and
        # starts nothing; one inside a fit is cancelled where it awaits. The
        # fit's *thread* cannot be interrupted — it is a daemon thread for
        # exactly that reason (`_in_daemon_thread`), so it is abandoned
        # rather than joined and does not hold the process open.
        app.state.warm_gate.stopping = True
        for tree in app.state.trees.values():
            for task in (tree.earliest_task, tree.warm_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass


def _eager_trees(app: FastAPI):
    """Which trees to load at startup rather than on first use.

    A **file** argument is one tree and nothing is saved by deferring it, so it
    loads eagerly and the single-tree case boots exactly as it always did. A
    **directory** defers everything, including the default — that is the whole
    point of §5.1 — unless `--eager` (`BREAKDOWN_EAGER=1`) asks for the default
    tree back, for a deployment that knows which tree its visitors open.
    """
    trees = app.state.trees
    if not trees:
        return []
    default = trees.get(app.state.default_tree)
    if default is None:
        return []
    if len(trees) == 1 or os.environ.get("BREAKDOWN_EAGER") == "1":
        return [default]
    return []


def _start_earliest_discovery(tree: TreeState) -> None:
    """History discovery runs in the background: one provider round-trip per
    metric would roughly double a cold load, and /meta must stay instant — it
    reports whatever has arrived."""
    if tree.fetcher is None or tree.parser is None:
        return
    tree.earliest_task = asyncio.create_task(_discover_earliest(tree))


async def _discover_earliest(tree: TreeState) -> None:
    """Fill `tree.earliest` metric by metric. Failure-soft per metric:
    earliest_date never raises by contract, and a surprise here must not
    take the app down with it."""
    provider_type = tree.parser.config.provider.type
    for metric in tree.parser.config.metrics:
        if metric.derived:
            # Nothing to ask a provider about: the series is computed from
            # parents, whose own history is what bounds it.
            continue
        query_name = provider_query_name(provider_type, metric)
        try:
            earliest = await asyncio.to_thread(tree.fetcher.earliest_date, query_name, metric.grain)
        except Exception as e:  # pragma: no cover - belt over the contract
            logger.info("earliest_date failed for '%s': %s", metric.name, e)
            earliest = None
        tree.earliest[metric.name] = earliest


#: `BREAKDOWN_WARM` values. "latest" fits every metric's default analysis in
#: the background after its tree loads (roadmap 3.10, step 1); "off", the
#: default, fits nothing until asked. Opt-in because it spends minutes of CPU
#: at every boot on fits a laptop session may never open.
WARM_MODES = ("off", "latest")


def _warm_mode() -> str:
    mode = os.environ.get("BREAKDOWN_WARM", "off").strip().lower() or "off"
    if mode not in WARM_MODES:
        logger.warning(
            "BREAKDOWN_WARM=%r is not one of %s; warming nothing.", mode, ", ".join(WARM_MODES)
        )
        return "off"
    return mode


def _start_warm(tree: TreeState) -> None:
    """Start the background warm for a freshly loaded tree, if enabled."""
    if _warm_mode() != "latest" or tree.data is None or tree.parser is None:
        return
    if tree.warm_task is not None and not tree.warm_task.done():
        return
    tree.warm = {"mode": "latest", "status": "planning"}
    tree.warm_task = asyncio.create_task(_warm_latest(tree, app.state.warm_gate))


#: How long the warm waits before retrying a step that found the tree's engine
#: guard held by an orphaned run (`EngineBusy`): the first wait, then doubling
#: to the ceiling, in seconds. An orphan is a real analysis finishing, so the
#: wait is on the scale of a fit, not of a network retry.
_WARM_BUSY_BACKOFF = (1.0, 30.0)


class _WarmStopped(Exception):
    """The shutdown flag was seen between two warm steps. Internal to the warm."""


def _in_daemon_thread(fn, *args) -> "asyncio.Future":
    """Run `fn(*args)` on a **daemon** thread and return an awaitable for it.

    The warm's stand-in for `asyncio.to_thread`, and the difference is the
    whole point: `to_thread` uses the loop's default executor, whose worker
    threads are joined twice on the way out — by `loop.shutdown_default_executor`
    and again by `concurrent.futures`' exit hook — so one background fit in
    flight held `docker stop` for the length of that fit. Measured 7.5s against
    an 8s stub; a real fit is minutes, which ends in SIGKILL (grill 2026-10-05
    M5). A daemon thread is joined by nobody.

    **What this does and does not bound.** A Python thread cannot be
    interrupted, so the fit is abandoned, not stopped: shutdown no longer
    waits for it, and it dies with the interpreter. Its sampler child
    processes are `multiprocessing` daemons, which the parent terminates at
    exit. Nothing is lost that mattered — a warm fit is by definition one
    nobody asked for, and its only output is a cache entry in a process that
    is going away. A fit a *person* requested still runs on the default
    executor and is still waited for; that is C41's orphan, not this.

    A result arriving after its awaiter was cancelled, or after the loop
    closed, is dropped.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def deliver(result, exc) -> None:
        if future.cancelled():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)

    def run() -> None:
        try:
            result, exc = fn(*args), None
        except BaseException as e:  # noqa: BLE001 - handed to the awaiter, whatever it is
            result, exc = None, e
        try:
            loop.call_soon_threadsafe(deliver, result, exc)
        except RuntimeError:  # the loop closed under us: the process is exiting
            pass

    threading.Thread(target=run, name="breakdown-warm", daemon=True).start()
    return future


async def _warm_step(tree: TreeState, gate: WarmGate, step):
    """Await one warm step, waiting out an orphaned engine run.

    `EngineBusy` means a cancelled request's thread still holds this tree's
    guard (roadmap C41). The step did not run, so it is retried after a
    backoff rather than counted — the first edition recorded it under
    `failed` and moved on, which reported a fit as attempted that never
    started and left the default analysis cold for the whole process. The
    locks are released while it waits, so nothing queues behind the retry.
    """
    delay, ceiling = _WARM_BUSY_BACKOFF
    while True:
        if gate.stopping:
            raise _WarmStopped()
        try:
            return await step()
        except EngineBusy:
            logger.info(
                "warm: tree '%s' is finishing an orphaned analysis; retrying in %.0fs",
                tree.id,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, ceiling)


async def _warm_latest(tree: TreeState, gate: WarmGate) -> None:
    """Fit what each metric's default analysis needs, one node at a time.

    **The lock is taken per fit, never for the whole warm.** `asyncio.Lock`
    wakes waiters in arrival order, so a person's request that arrives
    mid-warm runs as soon as the current fit finishes, at most one fit's wait
    (about 9s for the demo's daily node), not the whole warm's. The warm then
    queues behind it, and a fit the request made itself is not made twice:
    each node re-checks the cache under the lock before fitting.

    **One warm fit at a time in the whole process** (`WarmGate.lock`, taken
    outside the tree's own): every tree has its own task and its own lock,
    so without it N loaded trees are N concurrent samplers.

    Fits go in as the cache's *oldest* entries (`TraceView.put_oldest`), so a
    warm never evicts a fit somebody asked for. When the budget is too small to
    keep a warm fit at all, the warm stops and says so rather than churning.

    **It always ends in a status.** One unfittable node — a refusal, in
    `refusal_message`'s sense, which includes a failed sampler — is recorded
    under `failed` and skipped. Anything else is a defect in the warm or the
    engine: it is logged with its traceback and the status becomes `failed`
    with the error's class and message. Before that handler existed a
    `KeyError` ended the task silently and `/meta` went on reporting
    `status: running, done: 0` for the life of the process. Nothing here can
    take the tree down.
    """
    try:
        await _warm_run(tree, gate)
    except (asyncio.CancelledError, _WarmStopped) as e:
        tree.warm = {**tree.warm, "status": "cancelled"}
        if isinstance(e, asyncio.CancelledError):
            raise
    except Exception as e:  # noqa: BLE001 - a warm must never break serving, or die unseen
        logger.exception("warm: tree '%s' failed", tree.id)
        tree.warm = {**tree.warm, "status": "failed", "error": f"{type(e).__name__}: {e}"}


async def _warm_run(tree: TreeState, gate: WarmGate) -> None:
    dag, data = tree.parser.dag, tree.data

    async def plan():
        async with tree.lock:
            return await _in_daemon_thread(guarded, tree, plan_warm_fits, dag, data, tree.traces)

    fits, windows = await _warm_step(tree, gate, plan)
    total = len(fits)
    logger.info("warm: tree '%s' — %d fit(s) for %d default analyses", tree.id, total, len(windows))
    done, failed = 0, {}
    tree.warm = {
        "mode": "latest",
        "status": "running",
        "total": total,
        "done": 0,
        "failed": {},
        "windows": windows,
    }
    for fit_spec in fits:
        key = (fit_spec.node, fit_spec.fit_end)

        async def fit_one(key=key, fit_spec=fit_spec) -> bool:
            """Fit `key` unless it is already cached; False when the cache
            had no room to keep it."""
            async with gate.lock:
                async with tree.lock:
                    cached = tree.traces.get(key)
                    if cached is not None and cached_fit_is_usable(cached, "nuts"):
                        return True
                    fit = await _in_daemon_thread(
                        guarded, tree, fit_rca_node, dag, data, fit_spec.node, fit_spec.fit_end
                    )
                    tree.traces.put_oldest(key, fit)
                    return key in tree.traces

        try:
            kept = await _warm_step(tree, gate, fit_one)
        except (asyncio.CancelledError, _WarmStopped):
            raise
        except Exception as e:  # noqa: BLE001 - sorted into refusal or crash just below
            reason = refusal_message(e)
            if reason is None:
                raise  # not a refusal: `_warm_latest` logs it and says `failed`
            failed[f"{fit_spec.node}@{fit_spec.fit_end}"] = reason
            kept = True
        if not kept:
            logger.warning(
                "warm: tree '%s' stopped after %d of %d fits — the trace "
                "cache budget (BREAKDOWN_MAX_TRACE_BYTES) has no room left "
                "for a fit nobody has asked for yet.",
                tree.id,
                done,
                total,
            )
            tree.warm = {**tree.warm, "status": "stopped_cache_full", "done": done}
            return
        done += 1
        tree.warm = {**tree.warm, "done": done, "failed": dict(failed)}
    tree.warm = {**tree.warm, "status": "done"}
    logger.info(
        "warm: tree '%s' done — %d fit(s), %d failed", tree.id, total - len(failed), len(failed)
    )


app = FastAPI(title="breakdown API", lifespan=lifespan)


@app.exception_handler(EngineBusy)
async def _engine_busy_handler(request: Request, exc: EngineBusy):
    # 409, not 503: the server is healthy and the request is well-formed —
    # the resource (this tree's one engine slot) is momentarily held by an
    # orphaned run (roadmap C41). Retryable, and the body says when.
    return JSONResponse(status_code=409, content={"detail": str(exc)})


# `app.state` aliases the default tree's own state — see `BreakdownState`.
app.state = BreakdownState(app.state._state)


def _presents_token(request: Request, token: str) -> bool:
    """Whether this request carries `Authorization: Bearer <token>`.

    Compared as **bytes**, not str: `hmac.compare_digest` raises TypeError on a
    str containing non-ASCII, so a header of `Bearer sécret` used to be a 500
    from inside the middleware rather than the 401 every other wrong token
    gets — a trivially reachable error-page-vs-401 oracle (L3). Starlette
    decodes header values latin-1 (HTTP's byte-to-str mapping), so latin-1 is
    the exact inverse and round-trips the bytes the client actually sent; the
    token comes from the environment, which Python decoded utf-8. A value that
    cannot round-trip is not a token we issued, so it compares as empty rather
    than raising — still one constant-time comparison, on the same path.
    """
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    try:
        presented_bytes = presented.encode("latin-1")
    except UnicodeEncodeError:
        presented_bytes = b""
    token_bytes = token.encode("utf-8", "surrogateescape")
    return scheme.lower() == "bearer" and hmac.compare_digest(presented_bytes, token_bytes)


def _under(path: str, prefix: str) -> bool:
    """Prefix match on **path-segment boundaries**.

    `path.startswith("/mcp")` also matches `/mcphony`, which is the wrong shape
    of test for a security decision even when no such route exists today: the
    day someone adds `/metadata`, a `startswith("/meta")` open-list would hand
    it out. Only `/mcp` itself and things genuinely under it match here.
    """
    return path == prefix or path.startswith(prefix + "/")


# What stays reachable without a token even in BREAKDOWN_REQUIRE_AUTH mode.
# Deliberately an *allow*-list, so the gate fails closed: a route added
# tomorrow is gated by default rather than open until someone remembers it.
#
# - `/health` is liveness/readiness. `compose.yaml`'s healthcheck calls it with
#   no credentials, and orchestrators can't present one, so gating it makes a
#   correctly-configured deployment look dead.
# - `/ui` is a JS bundle, not data. Its *fetches* are gated, which is the
#   intended consequence: this mode assumes a reverse proxy (Cloudflare Access
#   and the like) injecting the header, or an operator who accepts that the
#   browser needs one. A login, a cookie or a token-in-the-URL would be hosted
#   mode (roadmap 3.5) and is deliberately not built here.
# - `/` is a one-line "the API is running" message and carries nothing.
# - `/manifest` is deployment identity (version, demo labels, snapshot
#   freshness) — metadata a probe needs precisely when it can't authenticate.
_OPEN_PATHS = frozenset({"/", "/health", "/manifest"})
_OPEN_PREFIXES = ("/ui",)

# Anything but an explicit off switch counts as on, so that a typo
# (`BREAKDOWN_REQUIRE_AUTH=ture`) closes the door rather than opening it.
_AUTH_OFF_VALUES = frozenset({"", "0", "false", "no", "off"})

_AUTH_MISCONFIGURED = (
    "BREAKDOWN_REQUIRE_AUTH is set but BREAKDOWN_API_TOKEN is empty, so every "
    "request would be checked against an empty secret and pass. Set "
    "BREAKDOWN_API_TOKEN, or unset BREAKDOWN_REQUIRE_AUTH."
)


def _open_path(path: str) -> bool:
    return path in _OPEN_PATHS or any(_under(path, prefix) for prefix in _OPEN_PREFIXES)


# The challenge every 401 from the gate carries (RFC 6750 §3). `error` is
# added only when credentials were actually presented: the RFC reserves it
# for that case, and the distinction is the diagnostic — a client whose
# header was stripped in transit (a proxy, a redirect it followed) should be
# told no token arrived, not sent off to rotate a token that was never seen.
_WWW_AUTHENTICATE = 'Bearer realm="breakdown"'


def _unauthorized(request: Request, path: str) -> JSONResponse:
    presented = "authorization" in request.headers
    challenge = _WWW_AUTHENTICATE + (', error="invalid_token"' if presented else "")
    requires = (
        "/mcp requires"
        if _under(path, "/mcp")
        else "This deployment sets BREAKDOWN_REQUIRE_AUTH, so every data route requires"
    )
    seen = (
        "The bearer token presented does not match this deployment's BREAKDOWN_API_TOKEN."
        if presented
        else "No Authorization header reached the server."
    )
    detail = f"{seen} {requires} `Authorization: Bearer <BREAKDOWN_API_TOKEN>`."
    return JSONResponse(
        {"detail": detail}, status_code=401, headers={"WWW-Authenticate": challenge}
    )


def _require_auth() -> bool:
    """Whether BREAKDOWN_REQUIRE_AUTH asks for the whole API to be gated."""
    value = os.environ.get("BREAKDOWN_REQUIRE_AUTH")
    return value is not None and value.strip().lower() not in _AUTH_OFF_VALUES


def _auth_config_error() -> Optional[str]:
    """The one auth configuration that must not be served: gate everything,
    with nothing to gate it against."""
    if _require_auth() and not os.environ.get("BREAKDOWN_API_TOKEN"):
        return _AUTH_MISCONFIGURED
    return None


@app.middleware("http")
async def bearer_token(request: Request, call_next):
    """The bearer-token gate. Two levels, both opt-in through the environment.

    **BREAKDOWN_API_TOKEN alone gates `/mcp`.** The MCP endpoint runs whole
    analyses, so exposing it off loopback without a gate hands anyone who finds
    the URL the tree and its data. Unset (the laptop default) keeps the
    loopback workflow friction-free; set closes that one surface and nothing
    else, which is what existing deployments already depend on.

    **BREAKDOWN_REQUIRE_AUTH=1 extends the same check to every data route** —
    /meta, /dag, /series, /metrics/*, /analyze/*, /shapley/*, /rca/*,
    /simulate, /progress/*, /trees, /trees/{id}/load and their
    `/trees/{tree_id}/…` aliases. Gating here rather than per route is what
    keeps the two mounts from drifting: the router is included twice, but the
    middleware sees one resolved path, so an alias cannot be gated differently
    from the route it aliases. `_OPEN_PATHS` names the exceptions.

    Set without a token it would gate everything against an empty secret and
    pass everything, so that combination is refused (503) rather than served —
    and `lifespan` says so loudly at startup.

    A down payment on hosted mode (roadmap 3.5), not a substitute for it: one
    shared secret, no per-user identity, no revocation short of a redeploy."""
    path = request.url.path
    if _open_path(path):
        return await call_next(request)

    config_error = _auth_config_error()
    if config_error:
        return JSONResponse({"detail": config_error}, status_code=503)

    token = os.environ.get("BREAKDOWN_API_TOKEN")
    if token and (_require_auth() or _under(path, "/mcp")):
        if not _presents_token(request, token):
            return _unauthorized(request, path)
    return await call_next(request)


@app.middleware("http")
async def ui_no_cache(request: Request, call_next):
    """Make browsers revalidate the no-build-step UI on every load.

    StaticFiles sends ETag/Last-Modified but no Cache-Control, so browsers
    heuristically cache /ui assets and keep showing a stale app.js/index.html
    after an upgrade. `no-cache` forces a conditional request each time —
    unchanged files still come back as cheap 304s."""
    response = await call_next(request)
    if request.url.path.startswith("/ui"):
        response.headers["Cache-Control"] = "no-cache"
    return response


static_dir = str(files("breakdown").joinpath("static"))
app.mount("/ui", StaticFiles(directory=static_dir, html=True), name="ui")

# MCP for AI assistants, at /mcp. The transport app is rebuilt by each
# lifespan run (see _McpMount), so the mount is a shim that delegates to
# the current one. The slash rewrite is added last, so it is the outermost
# middleware: `bearer_token` sees `/mcp/` either way, and `_under` gates
# both spellings alike.
app.mount("/mcp", _mcp_mount)
app.add_middleware(_McpTrailingSlash)


@app.get("/")
async def root():
    return {"message": "breakdown API is running. Visit /ui for the visualization."}


_HEALTH_ERROR_TEXT = {
    "parse_error": (
        "The default tree failed to parse. The full diagnostic is in the "
        "server log and on GET /trees (to a request presenting "
        "BREAKDOWN_API_TOKEN, when one is set)."
    ),
    "data_load_error": (
        "The default tree parsed but its data failed to load (a provider "
        "credential, an unreachable source, or a bad window). The full "
        "diagnostic is in the server log and on GET /trees (to a request "
        "presenting BREAKDOWN_API_TOKEN, when one is set); run "
        "`breakdown doctor --tree <path>` to diagnose the provider."
    ),
    "auth_config_error": (
        "Authentication is misconfigured: BREAKDOWN_REQUIRE_AUTH is set "
        "without BREAKDOWN_API_TOKEN, so data routes refuse to serve."
    ),
    "discovery_error": ("Tree discovery failed. The full diagnostic is in the server log."),
    None: "Startup failed. The full diagnostic is in the server log.",
}


@app.get("/health")
async def health(request: Request):
    """Liveness + readiness in one: always 200 (the process is up), with
    `status` distinguishing ok from degraded so orchestrators and the UI can
    react without treating a bad data source as a dead container.

    Reports on the **default** tree, like every other unprefixed route; the
    per-tree view is `GET /trees`, which carries each tree's own state."""
    state = request.app.state
    if state.startup_error is not None:
        # A stable classification, never the exception text (roadmap C43,
        # grill M6): this route is deliberately open — it must be safe for an
        # orchestrator to poll unauthenticated — and the raw text was leaking
        # the tree's SQL on a parse failure and provider hostnames and
        # usernames on a connection failure, through the one route auth
        # leaves open. The full diagnostic stays in the server log, and on
        # the `GET /trees` card for a caller who presents the token
        # (`_load_error_text`). Not offered here even to that caller: a
        # liveness body should be the same body for everyone.
        kind = state.startup_error_kind
        return {
            "status": "degraded",
            "error_kind": kind,
            "error": _HEALTH_ERROR_TEXT.get(kind, _HEALTH_ERROR_TEXT[None]),
        }
    # A parse failure sets `load_error`, which `startup_error` reads, so
    # reaching here means the default tree parsed — its provider and metric
    # count are known whether or not its data has been fetched yet.
    tree = state.trees[state.default_tree]
    parser = tree.parser
    data = tree.data
    # The data edge, so a monitor can see a stale serve (GitHub #117: a
    # production serve was down five days with `/health` the only thing being
    # polled, and it said ok). `data_through` is the tree-wide as-of date —
    # the *earliest* of the metrics' last fully covered dates, the same anchor
    # the node cards and the goal progress use — and `data_through_bounded_by`
    # names the metric(s) that set it. Still the min after per-metric windows
    # (#112): a short series no longer clips its siblings, but a stale feed is
    # still the fact a monitor is here to catch, and the max would keep looking
    # fresh while it sat frozen. `null` when nothing has been fetched (a lazily
    # loaded tree before its first request, or `provider: none`), never a date
    # invented from the requested window (rule 1); `state` says which.
    #
    # That promise had a hole exactly where it mattered (grill 2026-10-05 H3):
    # a window that misses the data altogether loads every flow as a run of
    # filled zeros reaching the *requested* end date, and this route answered
    # `ok` with that date. `_data_through` now takes only series with at least
    # one non-zero value as evidence of an edge, so a load in which no metric
    # was observed reports `null` here and names them in `no_nonzero_data`.
    # (The loader refuses an all-empty load outright; this is what the open
    # route says for a partly empty one, and for any load built another way.)
    through = _data_through(data) if data is not None else None
    body = {
        "status": "ok",
        "provider": parser.config.provider.type,
        "metrics": len(parser.config.metrics),
        "state": tree.state,
        "data_through": str(through.date()) if through is not None else None,
    }
    # `short_series` is the load-time record of which metrics fall short of
    # their grain's reach, verbatim from `/meta`, and `sparse_fills` which
    # sparse metrics had periods filled by declaration (#112): metric names,
    # ISO dates and counts — none of which is the SQL, hostname or exception
    # text C43 keeps off this route, but all of which is *the tree*.
    #
    # **One policy for the routes auth leaves open** (grill 2026-10-05 L12):
    # `/health` and `/manifest` carry nothing that names the tree's metrics to
    # a caller who has not presented a configured token. `/manifest` always
    # held to that — its card is stripped to identity — while this route grew
    # three name-bearing fields, and under BREAKDOWN_REQUIRE_AUTH it was the
    # one place an unauthenticated caller could read them. With a token set
    # and not presented, the three fields (and `no_nonzero_data`) are `null`
    # and `withheld` carries their counts, so a monitor still sees *that* a
    # feed is short and still has `data_through` to alert on. With no token
    # configured nothing is protected anywhere and the names stay, as before.
    detail = {
        "data_through_bounded_by": _data_through_bounded_by(data) if data is not None else [],
        "short_series": dict(data.short_series) if data is not None else {},
        "sparse_fills": dict(data.sparse_fills) if data is not None else {},
        "no_nonzero_data": _unobserved(data) if data is not None else [],
    }
    if _sees_protected(request):
        body.update(detail)
    else:
        body.update({key: None for key in detail})
        body["withheld"] = {
            "data_through_bounded_by": len(detail["data_through_bounded_by"]),
            "short_series": len(_short_series_metrics(detail["short_series"])),
            "sparse_fills": len(detail["sparse_fills"]),
            "no_nonzero_data": len(detail["no_nonzero_data"]),
        }
    return body


def _short_series_metrics(short_series: Dict[str, Any]) -> set:
    """The metric names inside `/meta`'s `short_series` record:
    `{grain: {trailing|leading: {reach, short: {metric: {...}}}}}`."""
    names = set()
    for edges in short_series.values():
        for edge in (edges or {}).values():
            names.update((edge or {}).get("short", {}))
    return names


@app.get("/manifest")
async def manifest(request: Request):
    """Which deployment answered: package version, the demo identity the
    deploy stamped into the environment (``BREAKDOWN_DEMO_*`` env vars), the
    default tree's index card, and snapshot freshness. One machine-readable
    card so an agent (see ``demo/demos.yaml`` / ``demo/check_demos.py``) can
    tell which demo it reached and how current its data is before exercising
    it. Metadata only, so it stays open under BREAKDOWN_REQUIRE_AUTH for the
    same reason `/health` does: it carries no tree data — which is also why
    the degraded path reuses `/health`'s classified-kind-plus-generic-sentence
    shape and `default_tree` is a redacted card (no `load_error`, whose raw
    text the C43 rule keeps off open routes)."""
    state = request.app.state
    body: Dict[str, Any] = {"app": "breakdown", "version": __version__}
    demo = {
        key.removeprefix("BREAKDOWN_DEMO_").lower(): value
        for key, value in sorted(os.environ.items())
        if key.startswith("BREAKDOWN_DEMO_") and value
    }
    if demo:
        body["demo"] = demo
    if state.startup_error is not None:
        kind = state.startup_error_kind
        body["status"] = "degraded"
        body["error_kind"] = kind
        body["error"] = _HEALTH_ERROR_TEXT.get(kind, _HEALTH_ERROR_TEXT[None])
        return body
    body["status"] = "ok"
    # Identity only, for every caller: the same open-route policy `/health`
    # states (no metric names, no raw error without the token), held here by
    # never copying those keys at all.
    card = _tree_card(state.trees[state.default_tree], reveal_errors=False)
    body["default_tree"] = {
        key: card[key] for key in ("id", "title", "provider", "metric_count", "state")
    }
    snapshot_dir = os.environ.get("BREAKDOWN_SNAPSHOT_DIR")
    if snapshot_dir:
        body["snapshots"] = _snapshot_summary(snapshot_dir)
    return body


def _snapshot_summary(directory: str) -> Optional[Dict[str, Any]]:
    """Count + latest fetch time from the snapshot store's manifest; None when
    the directory has no readable manifest (a non-snapshot deployment that
    still sets the env var, or a half-written store)."""
    from breakdown.snapshots import MANIFEST

    try:
        with open(os.path.join(directory, MANIFEST)) as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        return None
    cards = [e for e in entries.values() if isinstance(e, dict)]
    fetched = sorted(e["fetched_at"] for e in cards if e.get("fetched_at"))
    return {"count": len(cards), "latest_fetched_at": fetched[-1] if fetched else None}


def _data_through(data) -> Optional[pd.Timestamp]:
    """The tree-wide as-of date: the earliest of the metrics' last fully
    covered dates, or None when no metric's edge is known.

    The *min*, not the max: it is the date every metric in the tree has data
    through, the one anchor the node cards, the goal progress and `/health`
    all share, so the three cannot drift apart. Since per-metric windows
    (#112) an analysis that does not read the shortest series may run past
    this date; the anchor stays conservative on purpose, and
    `_data_through_bounded_by` says which metric holds it there.

    A series with no observation (`_unobserved`) has no edge to offer: its
    last period is the requested window's, filled, and counting it would
    publish a date nothing was read through. Such an edge is the window's end
    — the latest any series can have — so leaving it out moves this min only
    when *no* metric was observed, which is exactly when it must be None.
    """
    unobserved = set(_unobserved(data))
    edges = [
        e
        for e in (data.data_through(n) for n in data.grain_of if n not in unobserved)
        if e is not None
    ]
    return min(edges) if edges else None


def _unobserved(data) -> List[str]:
    """Metrics whose loaded series holds no evidence that anything was read:
    every period zero or undefined.

    That is what an empty result looks like once the boundary has aligned it
    — a flow is filled to zero across the whole requested window
    (`_align_to_spine`), a `sparse: true` flow by declaration
    (`sparse_fills[m].whole_window`) — and from the series alone it cannot be
    told from a source that really did return a row of zeros every period.
    Both are the same fact for the one question asked here, "through what
    date do we have data": a run of zeros to the end of the *requested*
    window says where the request ended, not where the data does. A derived
    node is included on the same terms; its series is its parents'.

    Read from the per-grain frames in one vectorized pass each, because
    `/health` is polled and must stay cheap on a 100-metric tree.
    """
    out = []
    for frame in data.frames.values():
        cols = [c for c in frame.columns if c in data.grain_of]
        if not cols or not len(frame):
            continue
        values = frame[cols].apply(pd.to_numeric, errors="coerce")
        blank = (values.isna() | (values == 0)).all(axis=0)
        out.extend(name for name, is_blank in blank.items() if is_blank)
    return sorted(out)


def _data_through_bounded_by(data) -> List[str]:
    """The metric(s) holding the tree-wide `_data_through` back — the feed to
    widen or repair when a monitor sees the date stop advancing.

    Empty when every metric shares the edge: then nothing is holding anything
    back, and a list of all 106 metrics would read as 106 stale feeds.
    """
    through = _data_through(data)
    if through is None:
        return []
    edges = {n: data.data_through(n) for n in data.grain_of}
    if all(e is None or e == through for e in edges.values()):
        return []
    return sorted(n for n, e in edges.items() if e == through)


def _goal_progress(tree: TreeState) -> Optional[Dict[str, Any]]:
    """Current-vs-target for a loaded tree that declares a goal, else None.

    `current` is the goal metric's value at the tree's own data edge — the same
    anchor the node cards use (the oldest `data_through` across the tree, and
    only periods *fully completed* by it) — so the index agrees with what the
    tree itself shows rather than quoting a fresher half-period nothing else
    displays. None for a tree that isn't loaded: §2.3's whole point is that the
    index says when it doesn't know, and a dash is the one honest answer there.
    A tree with no `tree.goal` simply has no progress to report — most trees
    don't, and that is not a gap.
    """
    meta = tree.meta
    goal = meta.goal if meta else None
    data = tree.data
    if goal is None or data is None or goal.metric not in data.grain_of:
        return None
    anchor = _data_through(data) or data.date_end
    grain = data.grain_of[goal.metric]
    series = data.series(goal.metric)
    day = pd.Timedelta(days=1)
    complete = [
        (next_start(d, grain) - day, v)
        for d, v in zip(series["date"], series[goal.metric])
        if next_start(d, grain) - day <= anchor
    ]
    if not complete:
        return None
    period_end, value = complete[-1]
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return {
        "current": float(value),
        "target": goal.target,
        "as_of": str(period_end.date()),
    }


def _tree_card(tree: TreeState, *, reveal_errors: bool) -> Dict[str, Any]:
    """One row of the index: what `GET /trees` can say from parsed YAML alone,
    plus progress when this tree happens to be loaded already.

    `reveal_errors` is required rather than defaulted so that a new caller has
    to decide: True puts the raw `load_error` on the card (a driver's or the
    parser's own text, which can quote generated SQL and server paths), False
    its classification. HTTP callers pass `_sees_protected(request)`; the MCP
    tool passes True, because `/mcp` sits behind the token whenever one is set.
    """
    meta = tree.meta
    goal = meta.goal if meta else None
    return {
        "id": tree.id,
        "title": tree.title,
        "description": meta.description if meta else None,
        "owner": meta.owner if meta else None,
        "period": meta.period if meta else None,
        "goal": goal.model_dump() if goal else None,
        "provider": tree.provider_type,
        "metric_count": len(tree.parser.config.metrics) if tree.parser else 0,
        # `loaded` | `loading` | `not_loaded` | `error`. This is the field that
        # keeps the lazy index honest: `progress: null` with `not_loaded` is
        # "we haven't looked", which must not render as a zero.
        "state": tree.state,
        # The raw text or, for a caller who may not read it, the
        # classification in a sentence; `load_error_kind` is the same
        # classification as a stable token (`parse_error` |
        # `data_load_error`), `null` on a tree with no error.
        "load_error": _load_error_text(tree, reveal_errors),
        "load_error_kind": tree.load_error_kind if tree.load_error is not None else None,
        "progress": _goal_progress(tree),
    }


@app.get("/trees")
async def list_trees(request: Request):
    """The index's data source. Answers from parsed YAML alone and **never
    triggers a load** — eight trees in a dbt repo is eight sets of warehouse
    round-trips, and this endpoint has to be instant on a cold process for the
    lazy loading below it to be worth anything."""
    state = request.app.state
    reveal = _sees_protected(request)
    discovery_error = state.discovery_error
    if discovery_error is not None and not reveal:
        discovery_error = _startup_error_text(request, discovery_error, "discovery_error")
    return {
        "default": state.default_tree,
        "trees": [_tree_card(t, reveal_errors=reveal) for t in state.trees.values()],
        # The discovery failure's full text lives here, not on /health
        # (roadmap C43): with zero trees there is no card to carry it, and
        # the UI's degraded banner reads the index anyway. This comment used
        # to say the route "is auth-gated whenever auth is configured", which
        # is true only under BREAKDOWN_REQUIRE_AUTH: with a token alone the
        # middleware gates `/mcp` and nothing else, so this route is open and
        # was handing the raw text — a driver error quoting generated SQL, the
        # server's absolute path to the tree — to anyone (grill 2026-10-05
        # H6). It is gated here instead, on the same predicate as `sql`/`bind`.
        "discovery_error": discovery_error,
    }


@app.post("/trees/{tree_id}/load")
async def load_tree_endpoint(tree_id: str, request: Request):
    """Explicit load, behind the index's **Load** affordance. Returns when the
    fetch completes; a second caller that arrives mid-fetch waits on the same
    lock rather than starting a second one."""
    tree = _tree(request)
    await _ensure_loaded(tree)
    return _tree_card(tree, reveal_errors=_sees_protected(request))


@router.get("/meta")
async def get_meta(request: Request):
    """Bootstrap info for the UI: metrics, data window, provider, fit status.
    `mode` tells the UI which surface to boot: "fitted" (data-backed) or
    "cold_start" (no data provider — what-if over declared beliefs only)."""
    tree = await _loaded_tree(request)
    _require_ready(tree, request)
    parser = tree.parser
    data = tree.data
    if data is None:
        return {
            "mode": "cold_start",
            "tree": tree.id,
            "provider": parser.config.provider.type,
            "metrics": [m.name for m in parser.config.metrics],
            "date_start": None,
            "date_end": None,
            "grains": {m.name: m.grain for m in parser.config.metrics},
            "kinds": {m.name: m.kind for m in parser.config.metrics},
            "data_through": {},
            "data_from": {},
            "earliest_available": {},
            "short_series": {},
            "sparse_fills": {},
            "fitted": [],
            "warm": {},
        }
    # A metric whose data edge is unknown is reported as `null`, not omitted.
    # Omitting it made "we don't know when this metric's data ends" and "this
    # metric doesn't exist" the same absence, so the UI's tree-wide as-of anchor
    # (a min over the present keys) silently skipped it and its card showed no
    # freshness row at all — a metric with no data quietly excluded from the
    # freshness calculation it should have been the worst case in.
    data_through = {}
    data_from = {}
    for name in data.grain_of:
        through = data.data_through(name)
        data_through[name] = str(through.date()) if through is not None else None
        span = data.span_of.get(name)
        data_from[name] = str(span[0].date()) if span is not None else None
    return {
        "mode": "fitted",
        "tree": tree.id,
        "provider": parser.config.provider.type,
        "metrics": [m.name for m in parser.config.metrics],
        "date_start": str(data.date_start.date()),
        "date_end": str(data.date_end.date()),
        "grains": dict(data.grain_of),
        "kinds": dict(data.kind_of),
        # Inclusive last covered date per metric (end of its last observed
        # period) — the honest data edge, which may lag the requested window
        # when a source mart is behind. `data_from` is the other end: the
        # first period the metric has, which may start after `date_start`
        # (a channel switched on in March). Together they are the metric's
        # own range, which since per-metric windows (#112) is the only range
        # that bounds analyses reading it.
        "data_through": data_through,
        "data_from": data_from,
        # Earliest date the provider has per metric (null = can't say), from
        # the background discovery task — dict(...) snapshots it for the same
        # worker-thread reason as `fitted` below. Lets the UI say "history
        # exists before --start-date; widen it to train on more".
        "earliest_available": dict(tree.earliest),
        # Per grain, which metrics fall short of the grain's reach and by how
        # much (GitHub #112): `{grain: {trailing?: {reach, short: {metric:
        # {ends, periods}}}, leading?: {reach, short: {metric: {starts,
        # periods}}}}}`, `{}` when every series agrees. Nothing is clipped by
        # it any more — each metric keeps its own range — but an analysis
        # that reads a short metric stops at its edge, and this is the same
        # fact the load log warns about, so a reader who sees "not fully
        # covered … `paid_spend` runs […]" can find the feed without the
        # server log.
        "short_series": dict(data.short_series),
        # Per `sparse: true` metric, the periods the load filled with zero by
        # the tree's own declaration (GitHub #112): `{metric: {first_row,
        # last_row, leading, interior, trailing, whole_window, filled}}`,
        # present only where something was filled. The complement of
        # `short_series`: that says what a short series *cost* the tree,
        # this says what a declared-sparse one was *given* instead.
        "sparse_fills": dict(data.sparse_fills),
        # `list(...)` snapshots the keys in one bytecode op rather than
        # iterating lazily: `run_rca` mutates this dict from a worker thread
        # (it is handed the cache directly and fits on demand), so a lazy
        # comprehension here raced it into "dictionary changed size during
        # iteration" — an intermittent 500 for one viewer precisely while
        # another's analysis ran, which is the single most likely way a
        # multi-viewer demo breaks (C8).
        "fitted": sorted({name for (name, _) in list(tree.traces)}),
        # The background warm of each metric's default analysis (roadmap 3.10),
        # `{}` when BREAKDOWN_WARM is off: `status` (planning | running | done
        # | failed | stopped_cache_full | cancelled), `done`/`total` fits, the
        # default window per target it warmed, and any fit that failed, by
        # `node@fit_end`. `failed` (the status) carries `error`, the class and
        # message of what stopped the warm; `cancelled` is a shutdown.
        "warm": dict(tree.warm),
    }


# What a node definition exposes that is infrastructure rather than modelling:
# `sql` is the metric's whole statement, `bind` the table plus its WHERE-clause
# business logic. Everything else in the definition (parents, priors, grain,
# dimensions) is the tree the UI draws.
_SENSITIVE_DEFINITION_FIELDS = ("sql", "bind")


def _definition_payload(definition, request: Request) -> Dict[str, Any]:
    """A `MetricDefinition` as this caller may read it — **the only way a
    definition leaves this module.**

    When `BREAKDOWN_API_TOKEN` is set and the caller doesn't present it, the
    `sql` and `bind` blocks are redacted to null: on a deployment that
    bothered to configure a token, "the graph is public" should not also mean
    "our fully-qualified table names and filter logic are public". Redacted
    to `null` rather than dropped, so a client reading `def.sql` sees an
    absent query rather than a KeyError. Unset (the laptop default) behaves
    exactly as before.

    This was a loop inside `GET /dag`. `GET /metrics/{name}` serialized the
    same model with a bare `model_dump()` one screen down and returned the
    whole `bind` — relation, columns, dimensions, filter — to the caller
    `/dag` had just redacted it from and `/metrics/{name}/query` had just
    refused with a 403: the third door on one secret, after C31 closed the
    second (grill 2026-10-05 H6). `tests/test_service_surface.py` fails on a
    `model_dump()` of a definition anywhere in `api/` or `mcp/` that does not
    come through here.
    """
    payload = definition.model_dump()
    if not _sees_protected(request):
        for key in _SENSITIVE_DEFINITION_FIELDS:
            if key in payload:
                payload[key] = None
    return payload


@router.get("/dag")
async def get_dag(request: Request):
    """The tree's shape and every node's definition.

    `/dag` is open by design — the UI is unauthenticated and needs the shape
    to draw anything — so each definition goes out through
    `_definition_payload`, which nulls `sql` and `bind` for a caller who has
    not presented a configured token. `GET /metrics/{name}` redacts through
    the same helper, and `GET /metrics/{name}/query` refuses under the same
    condition (roadmap C31) — an earlier edition of this docstring pointed
    callers there while that route had no gate at all, which was grill H2.
    """
    tree = _tree(request)
    _require_ready(tree, request)
    parser = tree.parser
    nodes = [
        [name, _definition_payload(attrs["definition"], request)]
        for name, attrs in parser.dag.nodes(data=True)
    ]
    return {"nodes": nodes, "edges": [list(e) for e in parser.dag.edges()]}


@router.get("/series")
async def get_series(request: Request):
    """Every metric's series at its native grain, for the node cards. Mixed
    grains mean there is no single shared date axis: each metric carries its
    own period-start dates. NaN -> null for valid JSON."""
    tree = await _loaded_tree(request)
    _require_data(tree, request)
    parser = tree.parser
    data = tree.data
    metrics = {}
    for m in parser.config.metrics:
        if m.name not in data.grain_of:
            continue
        s = data.series(m.name)
        metrics[m.name] = {
            "grain": data.grain_of[m.name],
            "dates": [str(d.date()) for d in s["date"]],
            "values": [
                None if (v is None or (isinstance(v, float) and not math.isfinite(v))) else float(v)
                for v in s[m.name].tolist()
            ],
        }
    return {"metrics": metrics}


@router.get("/metrics/{name}/query")
async def get_metric_query(name: str, request: Request, dimension: Optional[str] = None):
    """The query behind a metric's numbers, when the provider knows it.

    Principle 3 — never ship a number the engine can't defend — has had a hole
    in it: for most providers a user cannot see what was asked, so the number is
    unfalsifiable by exactly the person being asked to trust it. `warehouse` was
    the only exception, and only because the author wrote the SQL themselves.

    `sql: null` is a real answer rather than an error. `mock` synthesizes, and
    the semantic-layer providers hand a metric name to someone else's planner
    and never see SQL — so the response says which case it is instead of
    implying the query is missing.

    **When `/dag` redacts, this route refuses** (roadmap C31, grill H2). The
    redaction there nulled `sql`/`bind` behind `BREAKDOWN_API_TOKEN` while
    this route — which `get_dag`'s own docstring pointed callers at — handed
    the full statement to anyone, fully-qualified table names and filter
    logic included. It refuses with a 403 rather than nulling, because a
    redacted `sql: null` here would be indistinguishable from `mock`'s
    legitimate `sql: null` — a substitute wearing a real answer's shape,
    which is rule 1's defect.
    """
    # Degraded startup leaves no parser, so this needs the same 503 the data
    # endpoints give rather than an AttributeError. Provenance is *more* useful
    # when things are broken, but it still needs a tree that loaded.
    tree = await _loaded_tree(request)
    _require_ready(tree, request)
    if not _sees_protected(request):
        raise HTTPException(
            status_code=403,
            detail=(
                "Query provenance is redacted because BREAKDOWN_API_TOKEN is set "
                "and this request does not present it. Send the token as a "
                "Bearer authorization header to read the generated SQL."
            ),
        )
    parser = tree.parser
    metric = parser.get_metric(name)
    if not metric:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")

    provider = parser.config.provider.type
    fetcher = tree.fetcher
    payload = {
        "metric": name,
        "dimension": dimension,
        "provider": provider,
        "sql": None,
        "dialect": None,
        "executed": None,
        "note": None,
    }
    if dimension is not None:
        spec = metric.dimensions.get(dimension)
        if spec is None:
            raise HTTPException(
                status_code=404,
                detail=f"Metric '{name}' declares no dimension '{dimension}'",
            )
        dimension_source = spec.source
    else:
        dimension_source = None

    if fetcher is None:
        payload["note"] = "No provider is attached (the tree has no data)."
        return payload

    query_name = provider_query_name(provider, metric)
    # The loaded window, so a provider that can generate its query does so even
    # when a snapshot served the series and nothing executed this process.
    data = tree.data
    start, end = (
        (str(data.date_start.date()), str(data.date_end.date()))
        if data is not None
        else (None, None)
    )
    sql = fetcher.query_provenance(
        query_name,
        dimension_source,
        grain=getattr(metric, "grain", "day"),
        start_date=start,
        end_date=end,
    )
    if sql is None:
        payload["note"] = _NO_PROVENANCE.get(
            provider, f"The '{provider}' provider does not expose a query."
        )
        if dimension is not None and provider == "warehouse":
            payload["note"] = (
                "The warehouse provider does not support slicing yet "
                "(roadmap 2.8), so there is no sliced query to show."
            )
        return payload

    # Read through the snapshot wrapper: it delegates the query but carries
    # none of the provider's own attributes.
    inner = getattr(fetcher, "inner", fetcher)
    payload["sql"] = sql
    payload["dialect"] = getattr(inner, "dialect", None) or None
    # Whether this statement ran, or is what *would* run for the loaded window.
    # A snapshot hit serves the number without executing anything; the binding
    # still determines it exactly, so the query is real provenance either way —
    # but the reader is told which, rather than left to assume.
    if hasattr(inner, "executed"):
        payload["executed"] = bool(inner.executed(query_name, dimension_source))
        if not payload["executed"]:
            # "Not executed" has two causes and the reader deserves the right
            # one: a snapshot hit, or a series (a sliced form, typically) that
            # nothing has asked for yet. A provider that is never wrapped —
            # `duckdb`, whose files are the artifact — can only be the second,
            # and blaming a snapshot store it does not have would be the
            # fifth rule's defect in a sentence.
            payload["note"] = (
                "No query has run for this series in this process: it was served "
                "from a snapshot, or nothing has requested it yet. "
                if provider != "duckdb"
                else "No query has run for this series in this process yet "
                "(this provider is never snapshot-cached). "
            ) + "Shown is the statement the binding produces for this window."
    return payload


@router.get("/metrics/{name}")
async def get_metric(name: str, request: Request):
    tree = await _loaded_tree(request)
    _require_ready(tree, request)
    parser = tree.parser
    data = tree.data
    traces = tree.traces

    metric = parser.get_metric(name)
    if not metric:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")

    if data is None:
        # Cold-start tree: the definition (with its asserted baseline and
        # plausible band) is the whole story — there is no series to show.
        time_series = []
    else:
        try:
            series = data.series(name)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"No data found for metric '{name}'")
        # An undefined period is `null`, never a NaN and never a 0 (rule 3:
        # no engine result reaches an encoder unsanitized). `/series` has
        # always done this; this route did not, so one undefined rate period
        # was an unhandled 500 on the whole metric — which is exactly how the
        # White Cube demo's `churn_arpu` behaved before roadmap 1.11.
        time_series = [
            {
                "date": row["date"],
                name: None
                if (
                    row[name] is None
                    or (isinstance(row[name], float) and not math.isfinite(row[name]))
                )
                else float(row[name]),
            }
            for row in series.to_dict(orient="records")
        ]

    summary = None
    diagnostics = None
    inference_method = None
    fit_end = None
    fit_window = None
    fitted_parents = None
    dropped_parents = None
    interventions = None
    dropped_interventions = None
    fit = _pick_fit(traces, name)
    if fit is not None:
        summary = await asyncio.to_thread(_fit_summary, fit)
        diagnostics = fit.diagnostics
        # Top-level, not only `diagnostics.method` (roadmap C35): the sampler
        # and the window the fit ends at are the two facts that make one fit
        # comparable with another, and the Metric tab was left *inferring*
        # ADVI from the presence of a k̂. Same names the RCA node payload uses.
        inference_method = fit.inference_method
        fit_end = fit.fit_end
        # The parent axis of `summary`'s `beta_raw[i]` rows (issue #113). It
        # is `definition.parents` minus any parent the fit dropped for zero
        # variance, so a reader who indexes the summary by the definition's
        # list would hand a sibling's coefficient to the wrong parent; the
        # dropped ones are named with their reason so the absence of a row
        # reads as "excluded", not "zero".
        fitted_parents = list(fit.parents)
        dropped_parents = list(fit.dropped_parents)
        # Roadmap S24: the same two facts for the declared interventions —
        # the axis the summary's `beta_intervention_raw[i]` rows follow (a
        # separate axis from `fitted_parents`, never appended to it), and the
        # ones the fit left out because their indicator was constant over
        # its window, each with the reason.
        interventions = list(fit.interventions)
        dropped_interventions = list(fit.dropped_interventions)
        # The periods the fit actually trained on — the intersection of this
        # node's range and its parents' (#112), after the `fit_end` cut and
        # the lag trim — in the shape the RCA node payload already uses. A
        # fit on 60 of the loaded 100 periods is not a fit on 100, and the
        # Metric tab was left to infer the window from `time_series`, which
        # covers the node's whole range.
        # Roadmap S21 adds how many of those periods had a value
        # (`n_observed`) and which did not (`unobserved`).
        fit_window = fit_window_record(fit)

    return {
        # Redacted on the same terms as `/dag` (grill 2026-10-05 H6).
        "definition": _definition_payload(metric, request),
        "inference_method": inference_method,
        "fit_end": fit_end,
        "fit_window": fit_window,
        "fitted_parents": fitted_parents,
        "dropped_parents": dropped_parents,
        "interventions": interventions,
        "dropped_interventions": dropped_interventions,
        "time_series": time_series,
        "summary": summary,
        "diagnostics": diagnostics,
    }


@router.get("/metrics/{name}/ppc")
async def get_metric_ppc(name: str, request: Request):
    """Roadmap S10: the observed-vs-replicated series behind this node's
    posterior predictive verdict.

    A route of its own rather than a field on `GET /metrics/{name}`, and the
    reason is that route's own history: `_fit_summary` had to be memoized
    because `clearRCA` re-fetches *every* fitted metric back to back, and on a
    106-metric tree that is 106 requests. The band is ~88 kB of JSON per fitted
    node — measured on White Cube's `trials_started` over 790 days, and
    window-scaled, unlike everything else on that response — so folding it in
    would have made a bookkeeping loop move megabytes to repaint some edge
    labels. Only the metric card wants it, and only when it is open.

    Three answers, all 200, because "this node has no band" is information and
    not an error:

    - `ppc_status: null` — no fit is cached for this metric. Nothing was
      checked; the card says so and offers the Analyze button.
    - `band: null` with a `reason` — a fit exists and the check or the band
      could not be produced. Unchecked, named, never an empty chart (rule 3).
    - `band` — the arrays, all of length `band.n_periods`.
    """
    tree = await _loaded_tree(request)
    _require_ready(tree, request)
    metric = tree.parser.get_metric(name)
    if not metric:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")

    # The same `_pick_fit` the metric route summarizes, so the band and the
    # `ppc_status` rendered beside it always describe one fit. Two routes
    # choosing independently is how a chart comes to illustrate a verdict that
    # was reached about a different window.
    fit = _pick_fit(tree.traces, name)
    if fit is None:
        return {"metric": name, "ppc_status": None, "band": None, "reason": None}

    band = getattr(fit, "ppc_band", None)
    status = fit.diagnostics.get("ppc_status")
    if not band or band.get("reason") is not None:
        return {
            "metric": name,
            "ppc_status": status,
            "band": None,
            # A band withheld for its own reason says that reason; one absent
            # because the check never ran says the check's. Either way the
            # card prints a sentence, not a blank panel.
            "reason": (band or {}).get("reason")
            or (fit.diagnostics.get("ppc") or {}).get("reason")
            or "this fit stored no posterior predictive band",
        }
    return {"metric": name, "ppc_status": status, "band": band, "reason": None}


@router.post("/analyze/{name}")
async def analyze_metric(
    name: str,
    request: Request,
    inference_method: str = Query(default="nuts", pattern="^(nuts|advi)$"),
    # The budget is the engine's, not this route's (roadmap C27). This route
    # used to declare `tune=500` while `run_rca`/`run_scenario` inherited
    # `fit_metric`'s 1000, so the same node over the same window came back
    # from a different warm-up depending on which URL the reader called —
    # invisible in the payload, and a broken promise that a fit is a pure
    # function of (DAG, data, target). The knobs stay overridable per request;
    # only the *defaults* are now read from one place.
    draws: int = Query(default=NUTS_DRAWS, ge=50, le=5000),
    tune: int = Query(default=NUTS_TUNE, ge=50, le=5000),
    chains: int = Query(default=NUTS_CHAINS, ge=1, le=8),
    fit_end: Annotated[OptionalIsoDate, Query()] = None,
    # Grill L4: the one route that holds the tree lock for a whole NUTS run
    # was also the only analysis route with no progress channel — a second
    # viewer's /rca queued behind `/analyze?chains=8&draws=5000` polled
    # `{"stage": "waiting"}` with no way to learn what it was waiting for.
    run_id: Optional[str] = Query(
        default=None, description="Opaque id to poll on GET /progress/{run_id}"
    ),
):
    tree = await _loaded_tree(request)
    _require_data(tree, request)
    parser = tree.parser
    data = tree.data

    if name not in parser.dag:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")
    state = request.app.state
    report = _progress_reporter(state, run_id, "waiting")

    # `fit_end` lets the "confirm with NUTS" workflow reproduce exactly what
    # RCA fitted; `OptionalIsoDate` is what checks it is a date.
    #
    # And `random_seed` is the other half of that promise (roadmap S22). This
    # route passed no seed while `run_rca` and `run_scenario` both passed
    # `FIT_RANDOM_SEED`, so "reproduce exactly what RCA fitted" was reachable
    # in the window but not in the sampler — and with `?inference_method=advi`
    # the PSIS k-hat it reported changed between two identical requests
    # (1.23 then 1.91 on the demo's `customer_churn_rate`). A diagnostic that
    # answers differently about the same fit is not one.
    try:
        async with tree.lock:
            if report:
                report({"stage": "fitting", "metric": name, "current": 1, "total": 1})
            fit = await asyncio.to_thread(
                guarded,
                tree,
                fit_metric,
                parser.dag,
                data,
                name,
                draws=draws,
                tune=tune,
                inference_method=inference_method,
                chains=chains,
                fit_end=fit_end,
                random_seed=FIT_RANDOM_SEED,
            )
            _remember_fit(tree.traces, (name, fit_end), fit)
    # The one analysis route that had no refusal handler at all: a node with
    # too little history, or a `fit_end` before its data, raised `ValueError`
    # out of `fit_metric` and answered 500 with the diagnosis thrown away,
    # while /rca and /simulate turned the same error into a 422 (roadmap C38).
    except Exception as e:  # noqa: BLE001 - `_unprocessable` re-raises a crash
        raise _unprocessable(e)
    finally:
        if run_id:
            state.progress.pop(run_id, None)

    return {
        "status": "success",
        "message": f"Analysis complete for '{name}'",
        "inference_method": inference_method,
        # Same two fields `GET /metrics/{name}` carries, for the same reason:
        # the caller who just ran this fit is the one who most needs to hear
        # that a parent was left out of it (issue #113).
        "fitted_parents": list(fit.parents),
        "dropped_parents": list(fit.dropped_parents),
        # Roadmap S24, for the same reason: the caller who declared a step
        # is the one who most needs to hear it was sized — or that it fell
        # outside the fit window and was not.
        "interventions": list(fit.interventions),
        "dropped_interventions": list(fit.dropped_interventions),
        "diagnostics": fit.diagnostics,
    }


@router.get("/shapley/{name}")
async def get_shapley(
    name: str,
    request: Request,
    analysis_start: Annotated[IsoDate, Query(description="Start of analysis window (YYYY-MM-DD)")],
    analysis_end: Annotated[IsoDate, Query(description="End of analysis window (YYYY-MM-DD)")],
    reference_start: Annotated[
        OptionalIsoDate,
        Query(
            description="Start of baseline window (YYYY-MM-DD); omit both reference "
            "dates to default to the matched adjacent block before the analysis window"
        ),
    ] = None,
    reference_end: Annotated[
        OptionalIsoDate, Query(description="End of baseline window (YYYY-MM-DD)")
    ] = None,
):
    tree = await _loaded_tree(request)
    _require_data(tree, request)
    parser = tree.parser
    data = tree.data

    if name not in parser.dag:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")

    # Off the event loop and under the tree lock, like every other engine call
    # in this file (roadmap C33, grill H4): the enumeration is O(2ⁿ) and a
    # 10-parent node measured 1.09s inline — one unauthenticated request
    # freezing /health (the container healthcheck), every /progress poll and
    # every /ui asset for the duration. `MAX_SHAPLEY_PARENTS` caps the work;
    # it does not stop it landing on the loop.
    try:
        async with tree.lock:
            result = await asyncio.to_thread(
                guarded,
                tree,
                shapley_attribution,
                parser.dag,
                data,
                name,
                reference_start=reference_start,
                reference_end=reference_end,
                analysis_start=analysis_start,
                analysis_end=analysis_end,
            )
    # RuntimeError too (roadmap C38): `grains.fit_frame` raises it for an
    # empty grain join — a caller-fixable window/grain mismatch whose message
    # names the remedy — and it surfaced as an unhandled 500 with the
    # diagnostic thrown away, while a neighbouring loader wraps the identical
    # call in `except (ValueError, RuntimeError, KeyError)`.
    except Exception as e:  # noqa: BLE001 - `_unprocessable` re-raises a crash
        raise _unprocessable(e)

    return result


@router.post("/rca/{name}")
async def root_cause_analysis(
    name: str,
    request: Request,
    analysis_start: Annotated[IsoDate, Query(description="Start of analysis window (YYYY-MM-DD)")],
    analysis_end: Annotated[IsoDate, Query(description="End of analysis window (YYYY-MM-DD)")],
    reference_start: Annotated[
        OptionalIsoDate,
        Query(
            description="Start of baseline window (YYYY-MM-DD); omit both reference "
            "dates to default to the matched adjacent block before the analysis window"
        ),
    ] = None,
    reference_end: Annotated[
        OptionalIsoDate, Query(description="End of baseline window (YYYY-MM-DD)")
    ] = None,
    inference_method: str = Query(
        default="nuts",
        pattern="^(nuts|advi)$",
        description="Sampler for any node this analysis has to fit. `nuts` (default) is "
        "exact MCMC; `advi` is the mean-field approximation — faster, and reported with "
        "its PSIS k-hat so you can see how far off it is. Same values and same default as "
        "POST /analyze/{name} and POST /simulate.",
    ),
    run_id: Optional[str] = Query(
        default=None,
        description="Opaque client-generated id. Poll GET /progress/{run_id} for "
        "live stages while this request is in flight. Omit it and no progress is "
        "tracked at all.",
    ),
):
    tree = await _loaded_tree(request)
    _require_data(tree, request)
    parser = tree.parser
    data = tree.data

    if name not in parser.dag:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")

    state = request.app.state
    # Registered before the lock, so a run queued behind another one on **this
    # tree** can say that rather than looking wedged. The lock is per-tree:
    # another tree's simulation is not something this run waits for.
    report = _progress_reporter(state, run_id, "waiting")
    try:
        async with tree.lock:
            if report:
                report({"stage": "resolving"})
            # run_rca adds any traces it fits on demand to this tree's cache.
            try:
                result = await asyncio.to_thread(
                    guarded,
                    tree,
                    run_rca,
                    parser.dag,
                    data,
                    tree.traces,
                    name,
                    analysis_start=analysis_start,
                    analysis_end=analysis_end,
                    reference_start=reference_start,
                    reference_end=reference_end,
                    inference_method=inference_method,
                    progress=report,
                )
            # RuntimeError too (roadmap C38): grain-join and most PyMC
            # sampling failures subclass it, and both are named diagnoses the
            # caller can act on, not server faults. "Most": a chain that dies
            # in a multi-process run raises `ParallelSamplingError`, which
            # subclasses neither, so the judgement is `refusal_message`'s.
            except Exception as e:  # noqa: BLE001 - `_unprocessable` re-raises a crash
                raise _unprocessable(e)
    finally:
        if run_id:
            state.progress.pop(run_id, None)

    return result


def _fetch_sliced_cached(
    tree, parser, metric, dimension_source, start, end, selection=None
) -> pd.DataFrame:
    """Read-through slice cache: one provider query per
    (metric, dimension, grain, window[, selection]), reused across requests.
    The cache is the tree's own — two trees naming the same metric are two
    independent nodes, with independent fetches.

    A frame the provider rolled up answers one selection (top_k / values /
    the two windows it ranked over) and no other, so the selection is part
    of its key; a whole frame (`selection=None`) keeps the old key and still
    serves every selection, folded by the engine."""
    key = (metric.name, dimension_source, metric.grain, start, end, selection)
    cached = tree.slice_cache.get(key)
    if cached is not None:
        return cached
    provider_type = parser.config.provider.type
    query_name = provider_query_name(provider_type, metric)
    kwargs = {"grain": metric.grain, "kind": metric.kind}
    if selection is not None:
        kwargs["selection"] = selection
    df = tree.fetcher.fetch_metric_sliced(query_name, dimension_source, start, end, **kwargs)
    tree.slice_cache[key] = df
    return df


def _slice_selection(defn, spec, reference_start, reference_end, analysis_start, analysis_end):
    """The selection a provider may fold in its query (roadmap C32): the
    dimension's `top_k` / `values`, and the two windows snapped to the
    metric's grain — exactly the periods `slice_attribution` ranks over."""
    snapped_ref = snap_window(reference_start, reference_end, defn.grain)
    snapped_an = snap_window(analysis_start, analysis_end, defn.grain)
    if snapped_ref is None or snapped_an is None:
        return None  # slice_attribution refuses this by name; fetch whole
    # Bare ISO dates, never `YYYY-MM-DD 00:00:00`: the bounds become string
    # literals compared against a DATE_TRUNC result, and a DATE column beside
    # a timestamp-shaped literal is a type error on BigQuery.
    day = lambda d: str(pd.Timestamp(d).date())  # noqa: E731
    return SliceSelection(
        top_k=int(spec.top_k),
        values=tuple(str(v) for v in spec.values) if spec.values is not None else None,
        rank_windows=(
            (day(snapped_ref.first_start), day(snapped_ref.last_end)),
            (day(snapped_an.first_start), day(snapped_an.last_end)),
        ),
    )


def _slice_rollup_mode() -> str:
    """`sql` (default) lets a provider fold `top_k` in its query; `client`
    fetches every sliced frame whole, which is what a deployment wants when
    it relies on sliced snapshots for offline re-runs (docs/deploying.md)."""
    mode = os.environ.get("BREAKDOWN_SLICE_ROLLUP", "sql").strip().lower()
    if mode not in ("sql", "client"):
        logger.warning("BREAKDOWN_SLICE_ROLLUP=%r is not 'sql' or 'client'; using 'sql'.", mode)
        return "sql"
    return mode


def _fetch_flows_cached(
    tree, parser, metric, dimension_source, ref_start, ref_end, an_start, an_end
):
    """Read-through cache for the entity-flow transition matrix.

    Mirrors `_fetch_sliced_cached`, but keyed on both windows because a flow is
    a comparison between them rather than a series over one. Uncached, this was
    an extra FULL OUTER JOIN on every slice request — the same query, for the
    same windows, on every click.
    """
    key = (metric.name, dimension_source, ref_start, ref_end, an_start, an_end)
    cached = tree.flow_cache.get(key)
    if cached is not None:
        return cached
    df = tree.fetcher.fetch_entity_flows(
        provider_query_name(parser.config.provider.type, metric),
        dimension_source,
        ref_start,
        ref_end,
        an_start,
        an_end,
    )
    tree.flow_cache[key] = df
    return df


def _loaded_window(data) -> Tuple[str, str]:
    """The inclusive span the loaded data actually covers, as ISO dates.

    `date_start`/`date_end` are period *starts* (what /meta reports), so a
    month-grain tree's `date_end` is the 1st of its last month. The honest
    upper edge is the last date fully covered — `data_through`, the same anchor
    the node cards and the goal progress use — so a legitimate request for the
    end of the last month is not mistaken for one past the end of the data.
    """
    start = str(data.date_start.date())
    edges = [e for e in (data.data_through(n) for n in data.grain_of) if e is not None]
    end = max(edges) if edges else data.date_end
    return start, str(end.date())


def _require_window_loaded(data, span_start: str, span_end: str) -> None:
    """Reject a slice window that reaches outside the loaded data. Raises
    ValueError, which the endpoint turns into a 422.

    Called **before any provider call**: `_run_slice` fetches
    `min(reference_start, analysis_start) … max(reference_end, analysis_end)`,
    and nothing checked those dates beyond "they parse". A caller could ask for
    1900-01-01…2100-12-31 and get a 73,000-day warehouse scan, held under the
    tree's lock, whose frame then sat in the slice cache forever — even though
    the request went on to 422 for having no data in it. Checked here rather
    than in the endpoint because the reference window may be defaulted inside
    `_run_slice`: what matters is the span about to be fetched, not the span
    that was passed.
    """
    loaded_start, loaded_end = _loaded_window(data)
    if span_start < loaded_start or span_end > loaded_end:
        raise ValueError(
            f"Requested window {span_start}..{span_end} reaches outside the loaded "
            f"data window {loaded_start}..{loaded_end}. Slicing reads from the "
            "provider for the window you ask for, so it is restricted to the data "
            "this process loaded; restart with --start-date/--end-date covering "
            "the window you want."
        )


def _run_slice(
    tree,
    parser,
    data,
    defn,
    dimension,
    reference_start,
    reference_end,
    analysis_start,
    analysis_end,
):
    """Fetch the sliced frames (and the weight's, for a rate) and attribute.
    Sync — called via asyncio.to_thread under the tree's lock. The engine stays
    pure: all I/O happens here (slice_attribution keeps concrete dates, so
    omitted references resolve here too)."""
    reference_start, reference_end, reference_defaulted = resolve_reference_window(
        parser.dag,
        data,
        defn.name,
        analysis_start,
        analysis_end,
        reference_start,
        reference_end,
    )
    spec = defn.dimensions[dimension]
    span_start = min(reference_start, analysis_start)
    span_end = max(reference_end, analysis_end)
    _require_window_loaded(data, span_start, span_end)
    weight_defn = None
    if defn.kind == "rate":
        weight_defn = parser.get_metric(spec.weight)
        # Backstop only: `Parser._validate_dimension_weights` refuses this at
        # parse time (C12), so a served tree cannot reach it. Kept for callers
        # who assemble a DAG without the parser.
        if weight_defn.grain != defn.grain:
            raise ValueError(
                f"Rate '{defn.name}' (grain '{defn.grain}') has weight "
                f"'{spec.weight}' at grain '{weight_defn.grain}'; sliced weights "
                "must share the rate's grain."
            )
    # Fold outside top_k in the warehouse where the provider can do it
    # exactly (roadmap C32); otherwise fetch whole and say why. Asked once,
    # naming the weight, so a rate and its weight fold the same slices.
    provider_type = parser.config.provider.type
    selection = _slice_selection(
        defn, spec, reference_start, reference_end, analysis_start, analysis_end
    )
    rollup_reason = None
    if _slice_rollup_mode() == "client":
        rollup_reason = "BREAKDOWN_SLICE_ROLLUP=client: sliced frames are fetched whole."
    elif selection is None:
        rollup_reason = "no whole period in a window; fetched whole."
    else:
        rollup_reason = tree.fetcher.slice_rollup_refusal(
            provider_query_name(provider_type, defn),
            spec.source,
            defn.kind,
            provider_query_name(provider_type, weight_defn) if weight_defn else None,
        )
    if rollup_reason is not None:
        selection = None
    # The provider's own refusals pass through as they are — `SliceNotSupported`
    # and `ValueError` are worded for the caller. Anything else raised by the
    # fetch is the *source* objecting to the sliced query (a `column:` the
    # relation does not have is a `BinderException`, a shape the generator
    # cannot compile an `UnsupportedBinding`), and only this call site knows
    # which dimension it was about. It used to leave as a bare 500 on the
    # first slice click (grill 2026-10-05 M7).
    try:
        sliced = _fetch_sliced_cached(
            tree, parser, defn, spec.source, span_start, span_end, selection
        )
        weight_sliced = None
        if weight_defn is not None:
            weight_sliced = _fetch_sliced_cached(
                tree, parser, weight_defn, spec.source, span_start, span_end, selection
            )
    except (SliceNotSupported, ValueError):
        raise
    except Exception as e:  # noqa: BLE001 - a driver's error has no common base class
        logger.warning("Sliced query failed for '%s' by '%s': %s", defn.name, dimension, e)
        raise SliceQueryFailed(defn.name, dimension, spec.source, e) from e
    # Whether these slices are expected to sum comes from the binding, not from
    # the residual they produce — see `BaseDataFetcher.slice_additivity`.
    additivity = tree.fetcher.slice_additivity(
        provider_query_name(parser.config.provider.type, defn), spec.source
    )
    result = slice_attribution(
        defn,
        dimension,
        sliced,
        data.series(defn.name),
        reference_start,
        reference_end,
        analysis_start,
        analysis_end,
        weight_sliced=weight_sliced,
        additivity=additivity,
    )
    result["reference_defaulted"] = reference_defaulted
    # The engine reports which side folded; the reason a whole fetch happened
    # is known here, not there (rule 1: the substitute path is named).
    rollup = dict(result.get("rollup") or {"where": "client"})
    if rollup.get("where") != "sql" and "reason" not in rollup:
        rollup["reason"] = rollup_reason or (
            "the provider fetched the sliced frame whole; top_k was applied after the fetch."
        )
    result["rollup"] = rollup

    # Entity flows are a *diagnostic alongside* the attribution, never a second
    # decomposition of the same gap: they compare window-level sets, which do
    # not reconcile to a window-mean gap. Best-effort — a provider that cannot
    # classify entities simply has none to add, and that is not an error.
    try:
        transitions = _fetch_flows_cached(
            tree,
            parser,
            defn,
            spec.source,
            reference_start,
            reference_end,
            analysis_start,
            analysis_end,
        )
        # Fold to the same slices the attribution shows. Two panels side by side
        # that disagree on which slices exist is a worse read than either alone.
        result["entity_flows"] = entity_flows(transitions, top_k=spec.top_k, pinned=spec.values)
    except SliceNotSupported:
        result["entity_flows"] = None
    except Exception as e:  # a flow query failing must not lose the attribution
        logger.warning("Entity flows unavailable for '%s' by '%s': %s", defn.name, dimension, e)
        result["entity_flows"] = None
    return result


@router.post("/rca/{name}/slices")
async def slice_metric_gap(
    name: str,
    request: Request,
    dimension: Annotated[str, Query(description="Declared dimension name on the metric")],
    analysis_start: Annotated[IsoDate, Query(description="Start of analysis window (YYYY-MM-DD)")],
    analysis_end: Annotated[IsoDate, Query(description="End of analysis window (YYYY-MM-DD)")],
    reference_start: Annotated[
        OptionalIsoDate,
        Query(
            description="Start of baseline window (YYYY-MM-DD); omit both reference "
            "dates to default to the matched adjacent block before the analysis window"
        ),
    ] = None,
    reference_end: Annotated[
        OptionalIsoDate, Query(description="End of baseline window (YYYY-MM-DD)")
    ] = None,
):
    """Attribute `name`'s window-over-window gap across one dimension's slices.

    The traverse-then-slice follow-up to POST /rca/{name}: tree RCA says which
    upstream metric moved; this says where inside it. When slicing a lagged
    parent, pass the parent's own lag-shifted windows (a defaulted reference
    matches the metric's own timeline, not a lag-shifted one).
    """
    tree = await _loaded_tree(request)
    _require_data(tree, request)
    parser = tree.parser
    data = tree.data

    if name not in parser.dag:
        raise HTTPException(status_code=404, detail=f"Metric '{name}' not found")
    defn = parser.get_metric(name)
    if dimension not in defn.dimensions:
        raise HTTPException(
            status_code=422,
            detail=f"Metric '{name}' declares no dimension '{dimension}' "
            f"(declared: {sorted(defn.dimensions) or 'none'}).",
        )
    async with tree.lock:
        try:
            result = await asyncio.to_thread(
                guarded,
                tree,
                _run_slice,
                tree,
                parser,
                data,
                defn,
                dimension,
                reference_start,
                reference_end,
                analysis_start,
                analysis_end,
            )
        except SliceQueryFailed as e:
            # The dimension and the error class for everyone; the driver's
            # message — which quotes the generated SQL — only for a caller
            # who may read `sql`/`bind` (`_sees_protected`).
            raise HTTPException(
                status_code=422, detail=str(e) if _sees_protected(request) else e.public
            )
        # Every other refusal, `RuntimeError` included (roadmap C38): this
        # route caught `ValueError` and `SliceNotSupported` only, one release
        # after its three neighbours learned the rest.
        except Exception as e:  # noqa: BLE001 - `_unprocessable` re-raises a crash
            raise _unprocessable(e)

    return result


@router.post("/simulate")
async def simulate(
    scenario: ScenarioRequest,
    request: Request,
    inference_method: str = Query(
        default="nuts",
        pattern="^(nuts|advi)$",
        description="Sampler for any node this scenario has to fit. `nuts` (default) is "
        "exact MCMC; `advi` is the mean-field approximation — faster, and reported with "
        "its PSIS k-hat so you can see how far off it is. Same values and same default as "
        "POST /analyze/{name} and POST /rca/{name}.",
    ),
    run_id: Optional[str] = Query(
        default=None,
        description="Opaque client-generated id. Poll GET /progress/{run_id} for "
        "live stages while this request is in flight.",
    ),
):
    tree = await _loaded_tree(request)
    _require_ready(tree, request)
    parser = tree.parser
    data = tree.data

    state = request.app.state
    report = _progress_reporter(state, run_id, "waiting")
    try:
        async with tree.lock:
            if report:
                report({"stage": "resolving"})
            # run_scenario adds any traces it fits on demand to this tree's cache.
            try:
                result = await asyncio.to_thread(
                    guarded,
                    tree,
                    run_scenario,
                    parser.dag,
                    data,
                    tree.traces,
                    scenario,
                    inference_method=inference_method,
                    progress=report,
                )
            # Refusals — `ValueError`, `RuntimeError` (roadmap C38), a failed
            # sampler — are named diagnoses the caller can act on, not server
            # faults; see `_unprocessable`.
            except Exception as e:  # noqa: BLE001 - `_unprocessable` re-raises a crash
                raise _unprocessable(e)
    finally:
        if run_id:
            state.progress.pop(run_id, None)

    return result


@app.get("/progress/{run_id}")
async def get_progress(run_id: str, request: Request):
    """Live stage of an in-flight RCA or simulation started with this `run_id`.

    Deliberately cheap: no lock (the analysis holds it for its whole duration,
    so taking it here would deadlock the very thing being reported on) and no
    readiness check. It is a data route like any other for the bearer-token
    gate, so under BREAKDOWN_REQUIRE_AUTH a poller carries the same header the
    request it is polling for did. An unknown id is `{"stage": null}` with a 200 rather
    than a 404 — a finished run and a never-started one are the same answer to a
    poller, and neither is an error worth handling on the client.
    """
    return request.app.state.progress.get(run_id) or {"stage": None}


# Every data route is registered twice from this one router: bare (the default
# tree) and under `/trees/{tree_id}`. Handlers never see the id — `_tree()`
# reads it off `request.path_params` — so there is exactly one implementation
# of each endpoint and the aliases cannot drift from the routes they alias.
# Registered here, at the bottom, because `include_router` copies whatever the
# router holds at call time.
app.include_router(router)
app.include_router(
    router,
    prefix="/trees/{tree_id}",
    generate_unique_id_function=lambda route: f"tree_{route.name}",
)
