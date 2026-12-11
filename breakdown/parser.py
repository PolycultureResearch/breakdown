import datetime
import logging
import os
import re
from typing import Any, Dict, List, Literal, Optional, Tuple

import networkx as nx
import pandas as pd
import yaml
from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from breakdown.formula import referenced_names, validate_formula
from breakdown.grains import GRAINS, floor_period, is_finer, nests_in

logger = logging.getLogger(__name__)


class Prior(BaseModel):
    distribution: str
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("distribution")
    @classmethod
    def validate_distribution(cls, v: str) -> str:
        valid_dists = ["Normal", "HalfNormal", "Exponential", "LogNormal"]
        if v not in valid_dists:
            raise ValueError(f"Invalid distribution: {v}. Must be one of {valid_dists}")
        return v


class AssertedBaseline(BaseModel):
    """Declared operating point for cold-start mode (a tree with no data).

    `[low, high]` is read as the central 90% interval of a Normal — the same
    elicitation convention as what-if assumption effects — with `low == high`
    degenerating to a point. Units are mean per native grain period, exactly
    what a fitted baseline (`window_mean`) would be. Written in YAML either as
    the shorthand `baseline: 1200` or as `baseline: {low: 800, high: 1600}`.

    `distribution: LogNormal` (roadmap C7) reads the same `[low, high]` as the
    central 90% interval of a LogNormal instead — the natural shape for an
    order-of-magnitude belief about a positive quantity ("between 2 and 40
    signups a month"), where a Normal would put real mass at and below zero.
    Spelled exactly like the edge priors' distributions, and requiring
    `low > 0`, since a LogNormal has no support at zero.
    """

    low: float
    high: float
    distribution: Literal["Normal", "LogNormal"] = "Normal"

    @model_validator(mode="after")
    def check_bounds(self) -> "AssertedBaseline":
        if self.low > self.high:
            raise ValueError(f"baseline low ({self.low}) must be <= high ({self.high})")
        if self.distribution == "LogNormal" and self.low <= 0:
            raise ValueError(
                f"baseline distribution LogNormal requires low > 0 (got {self.low}); "
                "a LogNormal has no support at or below zero"
            )
        return self

    @property
    def mu(self) -> float:
        return (self.low + self.high) / 2.0

    @property
    def is_point(self) -> bool:
        return self.low == self.high


class PlausibleRange(BaseModel):
    """Declared honesty band for cold-start mode: the substitute for historical
    min/max when there is no history. A simulated value outside the bounds
    flags the node; `min: 0` recovers the non-physical (negative) check.
    Either bound may be omitted; at least one must be present."""

    min: Optional[float] = None
    max: Optional[float] = None

    @model_validator(mode="after")
    def check_bounds(self) -> "PlausibleRange":
        if self.min is None and self.max is None:
            raise ValueError("plausible must declare at least one of min/max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"plausible min ({self.min}) must be <= max ({self.max})")
        return self


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: Optional[str]) -> Optional[str]:
    """Expand ${VAR} references against the environment. Keeps secrets out of
    committed tree YAML — the config carries ${DATABRICKS_TOKEN}, not the value."""
    if value is None:
        return None

    def repl(m: "re.Match[str]") -> str:
        var = m.group(1)
        if var not in os.environ:
            raise ValueError(
                f"Provider config references environment variable '${{{var}}}' which is not set."
            )
        return os.environ[var]

    return _ENV_REF.sub(repl, value)


# Every provider a tree may name. A module constant so the invariant tests can
# ask each one the same questions (roadmap C66: how does it fold a stock?).
PROVIDER_TYPES = ("mock", "local", "cloud", "dbt", "warehouse", "duckdb", "none")


class DataProviderConfig(BaseModel):
    type: str = "mock"  # mock | local | cloud | dbt | warehouse | duckdb | none (alias "assumed")
    project_path: Optional[str] = None
    # `duckdb` provider (roadmap 2.2): a folder of CSV/Parquet exports, each
    # file queryable as a relation named by its stem (`orders.csv` -> `orders`).
    # A relative path is anchored to the tree file's directory by
    # `loading.resolve_data_dir` — the one place that knows the tree path — so
    # a tree and its exports move together and the server starts from anywhere.
    data_dir: Optional[str] = None
    # `duckdb` provider only. By default the connection is confined to
    # `data_dir`: no file outside it, no https:// or s3:// path, and the
    # configuration is locked so tree SQL cannot undo either (grill 2026-10-05
    # M10 — a `relation` or `bind.sql` used to read any file the process
    # could). `true` lifts all of that for a tree that reads from object
    # storage or another folder on purpose, and is logged at load. It is a
    # statement that this tree file is as trusted as the process.
    allow_external_access: bool = False
    # `dbt` provider: which profiles.yml target to use, and where to find it.
    # Both default to what dbt itself would pick for the project.
    target: Optional[str] = None
    profiles_dir: Optional[str] = None
    environment_id: Optional[str] = None
    host: Optional[str] = None
    token: Optional[str] = None
    # warehouse (direct SQL) provider
    http_path: Optional[str] = None
    # Databricks CLI auth profile (from `databricks auth login --profile ...`).
    # When set, the warehouse provider authenticates via the Databricks SDK's
    # unified OAuth instead of a PAT `token`; `host` is then read from the
    # profile if not given explicitly.
    profile: Optional[str] = None
    catalog: Optional[str] = None
    # `schema` in YAML; renamed to avoid shadowing BaseModel.schema
    db_schema: Optional[str] = Field(default=None, alias="schema")

    model_config = {"populate_by_name": True}

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        # `none` declares a cold-start tree (no data is ever fetched);
        # `assumed` is the same thing said from the tree author's seat.
        if v == "assumed":
            return "none"
        if v not in PROVIDER_TYPES:
            raise ValueError(
                "type must be one of: mock, local, cloud, dbt, warehouse, duckdb, none"
            )
        return v

    @field_validator(
        "project_path",
        "target",
        "profiles_dir",
        "environment_id",
        "host",
        "token",
        "http_path",
        "profile",
        "catalog",
        "db_schema",
        "data_dir",
        mode="after",
    )
    @classmethod
    def expand_env_vars(cls, v: Optional[str]) -> Optional[str]:
        return _expand_env(v)

    @model_validator(mode="after")
    def check_duckdb_data_dir(self) -> "DataProviderConfig":
        if self.type == "duckdb" and not self.data_dir:
            raise ValueError(
                "provider type 'duckdb' requires `data_dir`: the folder holding the "
                ".csv / .parquet exports (relative paths resolve against the tree file)."
            )
        if self.allow_external_access and self.type != "duckdb":
            # Refused rather than ignored: on any other provider the setting
            # would read as a restriction lifted when none was ever applied.
            raise ValueError(
                "`allow_external_access` applies to provider type 'duckdb' only "
                f"(it lifts the `data_dir` confinement); got type '{self.type}'."
            )
        return self


class GoalSpec(BaseModel):
    """A target a tree is being held to. Optional, like everything in `tree:`.

    Any tree may declare one — a five-year platform tree as readily as a
    quarterly push — and most trees won't. `metric` names a metric in this tree
    and is the one field here that can be wrong in a way the author cannot see,
    so `Parser._validate_goal` rejects a dangling name rather than leaving a
    silently dead card on the index. `direction` says which way is winning and
    defaults from the named metric's own `direction` (the tree already has the
    concept); `deadline` is optional too — a target with no date is a perfectly
    ordinary thing to be held to.
    """

    metric: str
    target: Optional[float] = None
    direction: Optional[str] = None
    deadline: Optional[str] = None

    @field_validator("direction")
    @classmethod
    def check_direction(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("up", "down"):
            raise ValueError(f"goal direction must be 'up' or 'down', got '{v}'")
        return v

    @field_validator("deadline")
    @classmethod
    def check_deadline(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        try:
            datetime.date.fromisoformat(v)
        except (ValueError, TypeError):
            raise ValueError(f"goal deadline must be a YYYY-MM-DD date, got '{v}'")
        return v


class TreeMeta(BaseModel):
    """The optional `tree:` block — a tree's identity as a document.

    **Every field is optional, including the block itself.** A process serves
    several trees and they are peers: a wide tree with revenue at the top, a
    marketing tree detailing channels and campaigns, a product tree about
    feature adoption, a tree standing behind a target. Nothing here says how
    long a tree should live or that it owes anyone a goal — a tree can declare
    only `title`, or nothing at all and take its identity from its filename.
    `id` is never declared here: it is always the filename stem, so two files
    can't claim one id.

    `period` is a free-form label the card shows ("2026-Q3", "FY27",
    "2026-2031"), deliberately unparsed; `goal.deadline` is the parsed date.
    """

    title: Optional[str] = None
    description: Optional[str] = None
    owner: Optional[str] = None
    period: Optional[str] = None
    goal: Optional[GoalSpec] = None


class Seasonality(BaseModel):
    period: int
    name: str

    @field_validator("period")
    @classmethod
    def check_period(cls, v: int) -> int:
        # A period of 2 is at the Nyquist limit of the grain it is declared in:
        # every Fourier term the model would fit is either identically zero or
        # collinear with the intercept, so the component is unidentifiable no
        # matter how much data arrives. That is a config error, not a data
        # shortage — reject it here rather than fitting pure-prior parameters.
        if v < 3:
            raise ValueError(
                f"seasonality period must be an integer >= 3 (in grain steps), got {v}. "
                "A period of 2 is unidentifiable at any sample size; a cycle needs "
                "more than two steps per period to be distinguishable from the level."
            )
        return v


#: The trend kinds a metric may declare (roadmap S8). `level` is the local
#: level every fit has carried; `local_linear` adds a slope state.
TREND_KINDS = ("level", "local_linear")


class TrendConfig(BaseModel):
    """Trend configuration for one metric.

    `sigma` is the prior scale on the level's per-step innovation in z-scored
    space — the knob that controls how much movement the trend is allowed to
    absorb before parents/seasonality must.

    `kind` (roadmap S8) picks the trend's structure: `level` is a random walk,
    whose forecast is flat; `local_linear` adds a slope state, so the level
    carries momentum and its forecast keeps moving. Unset means "the engine's
    default for this node" (`breakdown.engine.model.trend_kind`), which is
    `level` today — kept distinct from an explicit `level` so a role-based
    default can arrive later without overriding anyone's declared choice.

    `slope_sigma` is the prior scale on the slope's per-step innovation, also
    in z-scored space, and only means something under `local_linear`. Its
    default is tight, so the slope shrinks toward a constant drift; `0` fixes
    the slope innovation at exactly zero (a constant drift with a random-walk
    level around it).
    """

    type: str = "linear"
    kind: Optional[str] = None
    sigma: float = 0.05
    slope_sigma: float = 0.001

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        if v != "linear":
            raise ValueError(f"Unsupported trend type: {v}. Must be 'linear'.")
        return v

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in TREND_KINDS:
            raise ValueError(
                f"Unsupported trend kind: {v!r}. Must be one of {', '.join(TREND_KINDS)}."
            )
        return v

    @field_validator("sigma")
    @classmethod
    def validate_sigma(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("trend sigma must be > 0")
        return v

    @field_validator("slope_sigma")
    @classmethod
    def validate_slope_sigma(cls, v: float) -> float:
        if v < 0:
            raise ValueError("trend slope_sigma must be >= 0 (0 fixes a constant drift)")
        return v

    @model_validator(mode="after")
    def slope_sigma_needs_a_slope(self) -> "TrendConfig":
        # Refuse rather than ignore: a `slope_sigma` on a trend with no slope
        # would be read by nothing, and the author would believe it was.
        # Judged by value, not by whether the field was supplied: a definition
        # dumped and re-validated (`model_dump` writes every default) supplies
        # the default, and that round trip must not be refused.
        default = type(self).model_fields["slope_sigma"].default
        if self.slope_sigma != default and self.kind != "local_linear":
            raise ValueError(
                "trend slope_sigma is set but the trend has no slope: "
                "add `kind: local_linear`, or remove slope_sigma."
            )
        return self


#: The observation models a node may declare (roadmap S20). A named few, not a
#: modeling language:
#:
#: - `gaussian`: constant noise around the mean. The default, and the only one
#:   whose local level the NUTS fit integrates out exactly.
#: - `negative_binomial`: whole-number counts. Variance `mu + mu^2 / phi`, so
#:   it grows with the level and is never below a Poisson's; no mass below zero.
#: - `mean_scaled_gaussian`: Gaussian noise whose variance is proportional to
#:   the mean, with the proportion learned. For a non-negative quantity in any
#:   unit whose scatter grows with its level: currency built from discrete
#:   events, or a count less dispersed than a Poisson.
LIKELIHOODS = ("gaussian", "negative_binomial", "mean_scaled_gaussian")

INTERVENTION_KINDS = ("step", "pulse")
INTERVENTION_LEARN_MODES = ("history", "window")


class Intervention(BaseModel):
    """A known, dated change to a node's own level, declared by the author
    (roadmap S24, `knowledge/step_change_design.md` §3.2).

    Each entry becomes a **known 0/1 regressor** in the node's fit —
    `1[t >= date]` for a `step`, `1[date <= t <= until]` for a `pulse` — with
    one coefficient, on its own `beta_intervention` axis (never appended to
    `beta`, whose order is the parent list). The engine sizes the step; the
    author dates it. That division is the whole design: a level the model is
    free to move anywhere would reproduce anything, and a step the engine
    placed itself would be a finding nobody asserted.

    `prior` is stated in the node's business units — "about +150 orders a
    day, give or take 100" — because the indicator column is 0/1 and is not
    z-scored, so the coefficient *is* the step's size in those units.

    `learn_from` says which periods the fit may see to size it. `history`
    (the default) keeps RCA's fit-before-analysis rule: the coefficient is
    learned from instances inside the fit window, and an intervention with
    none there is dropped by name. `window` is the opt-in exception (Box &
    Tiao's intervention analysis): the node's RCA fit runs *through* the
    intervention's own periods so a one-off can be sized from the event
    itself, at the cost the design states and the payload repeats — the
    estimate is the shift coincident with the date, whatever caused it.
    """

    name: str
    date: datetime.date
    kind: str
    # `pulse` only: the last period the pulse is on. Absent = one period.
    until: Optional[datetime.date] = None
    prior: Optional[Prior] = None
    learn_from: str = "history"

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        # The name becomes a PyMC variable (`beta_intervention_<name>`), a
        # payload key and an `expected_signs` key, so it follows the same
        # identifier rule as a metric name in a formula.
        if not _IDENTIFIER.match(v):
            raise ValueError(
                f"intervention name {v!r} must be an identifier (letters, digits, "
                "underscores; not starting with a digit) — it names the fitted "
                "coefficient in the model and on every payload."
            )
        return v

    @field_validator("kind")
    @classmethod
    def check_kind(cls, v: str) -> str:
        if v not in INTERVENTION_KINDS:
            raise ValueError(
                f"intervention kind must be one of {list(INTERVENTION_KINDS)}, got {v!r}. "
                "`step` is 1 from `date` onward (a regime change: a price flip, a "
                "policy); `pulse` is 1 from `date` through `until` only (a one-off: "
                "an on-sale day, an outage)."
            )
        return v

    @field_validator("learn_from")
    @classmethod
    def check_learn_from(cls, v: str) -> str:
        if v not in INTERVENTION_LEARN_MODES:
            raise ValueError(
                f"intervention learn_from must be one of {list(INTERVENTION_LEARN_MODES)}, "
                f"got {v!r}. `history` (default) sizes the step from instances before "
                "the analysis window; `window` lets the fit see the intervention's own "
                "periods (see docs/yaml-reference.md, Interventions)."
            )
        return v

    @model_validator(mode="after")
    def check_until(self) -> "Intervention":
        if self.until is not None and self.kind != "pulse":
            raise ValueError(
                f"intervention '{self.name}' declares `until` with kind '{self.kind}'; "
                "`until` is only meaningful on a `pulse` (a step has no end — it is "
                "1 from `date` onward)."
            )
        if self.until is not None and self.until < self.date:
            raise ValueError(
                f"intervention '{self.name}' has until={self.until} before "
                f"date={self.date}; a pulse runs from `date` through `until`."
            )
        return self


_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SIMPLE_RATIO = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*/\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")

# Names that read like a ratio: conversion rates, CTRs, shares, averages,
# durations, and per-unit intensities. Used only for the `kind` lint below —
# it is a naming heuristic, so it warns and never rejects.
_RATE_SHAPED_NAME = re.compile(
    r"(^|_)(rate|ratio|pct|percent|share|ctr)(_|$)"
    r"|^(average|avg|mean|median)_"
    r"|^time_to_"
    r"|_per_"
)


class DimensionSpec(BaseModel):
    """A declared slicing dimension for a metric: the axis along which its
    window-over-window gap can be attributed to slices (geo, plan, channel…).

    `source` is the provider's dimension identifier — for the semantic-layer
    providers a MetricFlow dimension like `customer__region`; the mock
    provider synthesizes slices for any source. Written in YAML either as the
    shorthand `region: customer__region` or as a mapping.

    Slicing is analysis-time only: sliced series never enter the startup data
    or the fit path, so a dimension declaration never changes modeling.
    """

    source: str
    # Slices kept individually in responses; the rest fold into `__other__`.
    top_k: int = 8
    # Optional pin-list: exactly these slices are kept (rest -> __other__),
    # overriding the volume-ranked top_k selection.
    values: Optional[List[str]] = None
    # Blend-weight metric for rate metrics: the shares of this metric's sliced
    # series weight each slice's rate when recomposing the blended rate.
    #
    # Defaults to the node-level `denominator` (roadmap 1.11b), which is the
    # single source of truth for what a rate is a rate *of*. It used to be the
    # other way round — the fact was filed under slicing and existed only on
    # rates that happened to be sliceable, so the fetch and aggregation paths
    # could not see it. A `weight` that disagrees with the node's
    # `denominator` is refused rather than silently preferred: the blend
    # weights and the window aggregate would then be built from two different
    # beliefs about the same ratio.
    weight: Optional[str] = None
    # Reserved for the warehouse provider's sliced-SQL contract (a SELECT
    # returning `date, slice, value` with :start_date/:end_date). Not yet
    # consumed — declared here so the shape is stable.
    sql: Optional[str] = None

    @field_validator("top_k")
    @classmethod
    def check_top_k(cls, v: int) -> int:
        if not (2 <= v <= 20):
            raise ValueError(f"dimension top_k must be between 2 and 20, got {v}")
        return v


# A lone double-quoted identifier: the one spelling under which a name may
# hold anything at all, spaces included.
_QUOTED_IDENTIFIER = re.compile(r'"(?:[^"]|"")+"\Z')
# What a `relation` holding whitespace has to contain before it is SQL rather
# than a file somebody named `Orders Export`.
_SQL_IN_RELATION = re.compile(r"\b(select|from|join|where|union|with|values)\b|[()]", re.I)
# Words only, separated by spaces: the shape of a column header pasted in
# unquoted (`Order Date`), and of no SQL expression unless one of the words is
# an operator (`x IS NOT NULL`, `a AND b`, `ts AT TIME ZONE tz`).
_SPACED_WORDS = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\s+[A-Za-z_][A-Za-z0-9_]*)+\Z")
_WORD_OPERATORS = frozenset(
    "is not null and or in like ilike between as at time zone collate div mod "
    "true false unknown similar to escape xor isnull notnull glob rlike regexp "
    "distinct from case when then else end any all some".split()
)


def _refuse_unquoted_spaced_name(value: Optional[str], field: str) -> Optional[str]:
    """Refuse a binding column written as an unquoted name with spaces.

    Every column field of a binding is pasted into the generated statement as
    SQL, where `Order Date` is two tokens. It used to reach the SQL parser and
    come back as `Failed to parse 'DATE_TRUNC('DAY', Order Date) AS "date"'`
    at load (grill 2026-10-05 L2); the shape is recognisable here, at parse,
    and the remedy is one line.
    """
    token = (value or "").strip()
    if not _SPACED_WORDS.match(token):
        return value
    if any(word.lower() in _WORD_OPERATORS for word in token.split()):
        return value
    quoted = '"' + token + '"'
    raise ValueError(
        f"binding `{field}: {token}` reads as a column name containing spaces, "
        "which is not a name in SQL until it is quoted. Quote it as an "
        f"identifier inside the YAML string: `{field}: '{quoted}'`."
    )


class BindingDimension(BaseModel):
    """One sliceable dimension reachable from a binding's relation.

    Either a column on the relation itself (`{column: region}`) or a column on
    a conformed dimension table reached by a **many-to-one** join
    (`{join: dim_customers, key: customer_id, column: region}`). Many-to-one is
    the only join shape the contract admits: fan-out is definitionally
    impossible on it, so symmetric aggregates are never required. Anything
    else — chasm traps, bridge tables, multi-hop — belongs in an inline `sql:`
    relation, where the author owns the grain and the warehouse owns the
    testing.
    """

    column: str
    # The dimension relation to join, and the foreign key on the fact side.
    # `key` names the column on *this* binding's relation; the dimension table
    # is matched on its own column of the same name unless `to` says otherwise.
    #
    # `key`, not `on`: PyYAML is YAML 1.1, where a bare `on:` parses as the
    # boolean True, so an `on` field would silently drop the join key from
    # every unquoted declaration and leave the join unprovable. Pinned by
    # test_join_key_is_not_named_on_because_yaml_would_eat_it.
    join: Optional[str] = None
    key: Optional[str] = None
    to: Optional[str] = None

    @field_validator("column", "key", "to")
    @classmethod
    def check_names_are_quoted(cls, v: Optional[str], info) -> Optional[str]:
        return _refuse_unquoted_spaced_name(v, info.field_name)

    @model_validator(mode="after")
    def check_join(self) -> "BindingDimension":
        if self.join is None and (self.key is not None or self.to is not None):
            raise ValueError(
                "Binding dimension declares `key`/`to` without `join`; drop them "
                "if the column is on the relation itself."
            )
        if self.join is not None and self.key is None:
            raise ValueError(
                f"Binding dimension joins '{self.join}' but declares no `key` "
                "(the foreign-key column on this binding's relation). A join "
                "with no key cannot be proven many-to-one."
            )
        return self


class EntityGrainSpec(BaseModel):
    """How to resolve a non-additive metric to one row per (entity, period),
    where it becomes an exact sum over slices (roadmap 3.8 §4).

    A `count_distinct` metric's slices overstate the total whenever an entity
    holds several values of a dimension inside a period — a subscription
    `active` in the morning and `cancelled` by evening is counted once in the
    metric and once in each status. Picking one value per entity per period
    makes `Σ_g slices == metric` hold exactly, and the existing sum attribution
    then runs unchanged with a zero residual for a real reason.

    `resolve` has **no default on purpose**. `first` and `last` answer different
    business questions — *what state did they arrive in* versus *what state did
    they end in* — and which is right is not ours to guess. `error` is for an
    author who believes their data is already single-valued and wants that
    enforced rather than silently corrected.
    """

    # Defaults to the binding's own relation; declared separately only when the
    # entity-grain table is a different one.
    relation: Optional[str] = None
    resolve: str

    @field_validator("resolve")
    @classmethod
    def check_resolve(cls, v: str) -> str:
        if v not in ENTITY_RESOLUTIONS:
            raise ValueError(
                f"entity_grain.resolve must be one of {list(ENTITY_RESOLUTIONS)}, got '{v}'"
            )
        return v


# How a multi-valued entity collapses to one row per period. `error` resolves
# nothing — it asserts the data is already single-valued, which `doctor` checks.
ENTITY_RESOLUTIONS = ("first", "last", "error")

# Aggregations the binding contract admits. Deliberately small: each one has a
# defined decomposition (see semantic_layer_connectivity_design.md §7), and a
# metric whose aggregation is not on this list must supply an inline `sql:`
# relation that reduces it to one that is.
BINDING_AGGS = ("sum", "count", "count_distinct", "ratio", "average", "last")

# Aggregations whose slices do not sum, so the engine may never auto-aggregate
# them across time (`resample_up` sums flows — summing daily distinct users is
# not monthly distinct users).
NON_ADDITIVE_AGGS = ("count_distinct",)


class BindingSpec(BaseModel):
    """How one node gets one series: a **fetch descriptor**, not a semantic
    layer (semantic_layer_connectivity_design.md §4).

    The boundary test for every field here is whether it describes fetching a
    single series for a single node, rather than shared org-wide semantics.
    Reusable dimension groups, metric-on-metric references (that is `formula` —
    the DAG, which is already ours), joins beyond fact -> conformed dimension,
    governance and caching are all permanently out of scope, and the escape
    hatch absorbs the pressure: **`sql:` answers every feature request first.**

    Note `bind.sql` and the legacy top-level `MetricDefinition.sql` are
    different contracts and are mutually exclusive. `MetricDefinition.sql` is
    the `warehouse` provider's finished series (`SELECT ... -> date, value`);
    `bind.sql` is a *relation* standing in for a table — one row per
    `grain_key` — which the binding then aggregates. Naming them alike is
    deliberate (both are "write SQL instead"), but confusing them silently
    produces a wrong shape, so declaring both is rejected.
    """

    # Exactly one of these: a table reference, or an inline relation.
    relation: Optional[str] = None
    sql: Optional[str] = None

    # The column making the relation one row per grain. Load-bearing: `doctor`
    # asserts count(*) == count(distinct grain_key) at bind time, which turns
    # silent fan-out into a startup error. MetricFlow and Cube cannot do this —
    # they accept declared relationships on trust.
    grain_key: str
    time_column: str
    # A strptime-style format for `time_column`, `duckdb` provider only (grill
    # 2026-10-05 H2). A CSV has no types: `01/02/2025` is January 2nd or
    # February 1st depending on who exported it, and `read_csv_auto` picks one
    # from a sample without saying which. When the file's own values do not
    # settle it the load is refused until this is declared; once declared, the
    # column is read as text and every value must parse with it. Absent is
    # right for ISO dates (`2025-01-31`), for anything a day above 12 already
    # settles, and for Parquet, which stores a typed date.
    date_format: Optional[str] = None
    # The finest period `time_column` distinguishes: the source holds one row
    # per `grain_key` per `time_grain` (roadmap C66). Absent means `day`, which
    # is what MetricFlow assumes of an undeclared time dimension and what every
    # daily export is. It matters only for a `kind: stock`: a node coarser than
    # this has several snapshots folded into each period by `agg`, and a sum of
    # snapshots is not a level, so that node is refused at load. A source that
    # really is one row per week or month — a monthly balance export, or a
    # `bind.sql` that already picks each period's closing snapshot — declares it
    # here. `sql:` cannot say this: breakdown never reads the relation's
    # cadence out of a query. The dbt importer fills it from the manifest's
    # `time_granularity`.
    time_grain: Optional[str] = None

    agg: str
    # The aggregated column/expression, for every agg except `ratio`.
    measure: Optional[str] = None
    # Required for `ratio`, as separate measures — this is what makes a ratio
    # decomposable into within-slice movement, denominator mix shift, and the
    # cross term. Without them a ratio can only be approximated, and applying
    # additive attribution to a ratio produces a confidently wrong root cause.
    numerator: Optional[str] = None
    denominator: Optional[str] = None
    # The entity a non-additive metric counts. Decomposition happens at the
    # grain where the metric becomes a sum (§8), which requires knowing what
    # the distinct thing *is*.
    entity_key: Optional[str] = None
    # Resolution to one row per (entity, period). Present means slices are
    # expected to sum exactly; absent means they may overlap.
    entity_grain: Optional[EntityGrainSpec] = None

    dimensions: Dict[str, BindingDimension] = Field(default_factory=dict)

    # Row-level predicates, ANDed, over columns of **this binding's own
    # relation**, unqualified (roadmap 2.17). Empty and absent mean the same
    # thing: no filter.
    #
    # **Import-only.** This is the one field on `BindingSpec` a tree author may
    # not write, and `MetricDefinition.check_where_is_import_only` is what
    # enforces it. `bind.sql` already expresses every hand-written filter, and
    # §4.1's stop rule admits a new field only when `sql:` genuinely cannot
    # express the thing — a shorter spelling is convenience, which is what the
    # rule forbids. The importer has no `sql:` escape hatch (composing a SELECT
    # around a manifest predicate means rendering its Jinja anyway, and then
    # hiding the predicate inside a subquery where `doctor` cannot see it), so
    # the boundary moved from *which fields exist* to *which fields an author
    # may write*. An import-only field must be fully derivable from the source
    # artifact with no information from the author; the moment one needs a hint
    # or an override it is an authoring field again.
    #
    # A list rather than a joined string, because dbt's `WhereFilterIntersection`
    # is an AND of separate predicates and keeping the structure lets a skip
    # reason, a `doctor` line or a *show query* panel quote the one predicate
    # that matters. Unqualified, because the fact alias is a `dbt_sql` concept
    # and five builders alias differently — qualification happens at build time.
    where: List[str] = Field(default_factory=list)

    @field_validator("agg")
    @classmethod
    def check_agg(cls, v: str) -> str:
        if v not in BINDING_AGGS:
            raise ValueError(f"binding agg must be one of {list(BINDING_AGGS)}, got '{v}'")
        return v

    @field_validator("time_grain")
    @classmethod
    def check_time_grain(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in GRAINS:
            raise ValueError(f"binding time_grain must be one of {list(GRAINS)}, got '{v}'")
        return v

    @field_validator("relation")
    @classmethod
    def check_relation_is_a_reference(cls, v: Optional[str]) -> Optional[str]:
        # A relation is a table reference, not a query. Catching this here is
        # worth a validator because the failure is otherwise a warehouse syntax
        # error thrown from inside a generated query at startup.
        #
        # Whitespace alone is no longer the test (grill 2026-10-05 L2): the
        # `duckdb` provider advertises each file's stem as its relation, and
        # `Orders Export.csv` is an ordinary thing for an export to be called.
        # A quoted identifier is one name whatever it holds, and an unquoted
        # name with spaces but nothing SQL in it is left for
        # `MetricTreeConfig.check_relation_names`, which knows the provider.
        if v is None or _QUOTED_IDENTIFIER.match(v):
            return v
        spaced = any(c.isspace() for c in v)
        if ";" in v or (spaced and _SQL_IN_RELATION.search(v)):
            raise ValueError(
                f"binding relation '{v}' looks like SQL rather than a table "
                "reference; use `sql:` for an inline relation."
            )
        return v

    @field_validator(
        "grain_key", "time_column", "measure", "numerator", "denominator", "entity_key"
    )
    @classmethod
    def check_names_are_quoted(cls, v: Optional[str], info) -> Optional[str]:
        return _refuse_unquoted_spaced_name(v, info.field_name)

    @field_validator("date_format")
    @classmethod
    def check_date_format(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and "%" not in v:
            raise ValueError(
                f"binding date_format {v!r} holds no strptime specifier; write the "
                "format of the time column's text, e.g. '%m/%d/%Y' or '%d.%m.%Y %H:%M'."
            )
        return v

    @model_validator(mode="after")
    def check_source(self) -> "BindingSpec":
        if (self.relation is None) == (self.sql is None):
            raise ValueError(
                "A binding needs exactly one of `relation` (a table reference) "
                "or `sql` (an inline relation producing one row per grain_key)."
            )
        return self

    @model_validator(mode="after")
    def check_measures(self) -> "BindingSpec":
        if self.agg == "ratio":
            missing = [f for f in ("numerator", "denominator") if getattr(self, f) is None]
            if missing:
                raise ValueError(
                    f"A `ratio` binding needs {' and '.join(missing)}. A ratio "
                    "must be fetched as two separate measures so its change can "
                    "be split into within-slice movement and mix shift; "
                    "attributing a pre-divided ratio additively reports a "
                    "confidently wrong cause."
                )
            if self.measure is not None:
                raise ValueError(
                    "A `ratio` binding declares `numerator` and `denominator`, not `measure`."
                )
        else:
            if self.measure is None:
                raise ValueError(
                    f"A `{self.agg}` binding needs a `measure` (the column or "
                    "expression it aggregates)."
                )
            offenders = [f for f in ("numerator", "denominator") if getattr(self, f) is not None]
            if offenders:
                raise ValueError(
                    f"`{'`/`'.join(offenders)}` only apply to `agg: ratio`, not '{self.agg}'."
                )
        return self

    @model_validator(mode="after")
    def check_entity_key(self) -> "BindingSpec":
        if self.agg == "count_distinct" and self.entity_key is None:
            raise ValueError(
                "A `count_distinct` binding needs an `entity_key`. Its slices "
                "genuinely do not sum — one entity appears in several — so "
                "decomposition has to happen at the grain where the metric "
                "becomes a sum, and that needs to know what the entity is."
            )
        if self.agg == "last" and self.dimensions and self.entity_key is None:
            raise ValueError(
                "A sliced `last` binding needs an `entity_key`. A stock is "
                "additive across dimensions but not across time, so attributing "
                "its change across slices requires stock-and-flow at the entity "
                "grain. Drop the dimensions to serve trend only."
            )
        return self

    @model_validator(mode="after")
    def check_entity_grain(self) -> "BindingSpec":
        if self.entity_grain is None:
            return self
        if self.entity_key is None:
            raise ValueError(
                "`entity_grain` needs an `entity_key`: resolving to one row per "
                "entity per period requires knowing what the entity is."
            )
        if self.agg == "count_distinct" and self.measure != self.entity_key:
            # Resolving to entity grain makes `Σ_g slices` the distinct entity
            # count. If the metric counts something else, that sum is not the
            # metric and the reconciliation it promises would be false.
            raise ValueError(
                f"`entity_grain` on a `count_distinct` binding requires "
                f"`entity_key` to be the counted column: this counts "
                f"'{self.measure}' but resolves entity '{self.entity_key}'. "
                "Resolving a different entity would make the slices sum to a "
                "number that is not this metric."
            )
        return self

    @property
    def resolves_to_entity_grain(self) -> bool:
        """A resolution actually runs, collapsing each entity to one slice per
        period — so the slices are made to sum.

        `resolve: error` is deliberately excluded. It *asserts* the data is
        already single-valued rather than correcting it, and an assertion is
        not a resolution: nothing in the query makes it true. Treating the two
        alike claimed `additivity: exact` while serving the naive, possibly
        overlapping query — a false label on exactly the number this feature
        exists to make trustworthy.
        """
        return self.entity_grain is not None and self.entity_grain.resolve != "error"

    @property
    def asserts_entity_grain(self) -> bool:
        """The author declared `resolve: error` — single-valuedness is claimed
        but unverified at query time. `doctor` is what checks it."""
        return self.entity_grain is not None and self.entity_grain.resolve == "error"

    @model_validator(mode="after")
    def check_dimension_names(self) -> "BindingSpec":
        for key in self.dimensions:
            if not _IDENTIFIER.match(key):
                raise ValueError(
                    f"Binding dimension name '{key}' must be an identifier "
                    "(letters, digits, underscores; not starting with a digit)."
                )
        return self

    @property
    def is_non_additive(self) -> bool:
        """Slices do not sum, so the series may never be auto-aggregated across
        time. Consulted by the grain rules in `Parser._validate_grains`."""
        return self.agg in NON_ADDITIVE_AGGS


class MetricFormat(BaseModel):
    """How a metric's big number is displayed on its node card. Presentation
    only — never affects modeling. Written in YAML either as the shorthand
    `format: currency` or as a mapping with any of these keys."""

    style: str = "number"  # "currency" | "percent" | "number"
    unit: Optional[str] = None  # small caption under the value, e.g. "sessions", "ms"
    decimals: Optional[int] = None  # fixed fraction digits; None = automatic
    compact: Optional[bool] = None  # k/M/B notation; None = auto (currency compacts large values)
    symbol: str = "$"  # currency symbol, when style == "currency"

    @field_validator("style")
    @classmethod
    def check_style(cls, v: str) -> str:
        if v not in ("currency", "percent", "number"):
            raise ValueError(f"format.style must be 'currency', 'percent', or 'number', got '{v}'")
        return v

    @field_validator("decimals")
    @classmethod
    def check_decimals(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (0 <= v <= 10):
            raise ValueError(f"format.decimals must be between 0 and 10, got {v}")
        return v


#: The two shapes of `accumulates:` (roadmap S26,
#: `knowledge/time_and_correlated_causes_design.md` §3.2). Named on every
#: payload that describes an accumulating stock, so a reader can tell which
#: identity the decomposition replayed.
ACCUMULATION_FORMS = ("flows", "rate")


class Accumulation(BaseModel):
    """A stock's bookkeeping identity: how it changes from one period to the
    next (roadmap S26).

    Two forms, told apart by whether `exit_rate` is given:

    - **Form F, `flows`** — `S[t] = S[t-1] + Σ inflows[t] − Σ outflows[t]`.
      The inflows and outflows are the stock's parents, and each is a path the
      attribution can credit.
    - **Form R, `rate`** — `S[t] = S[t-1] · (1 − h[t]) + Σ inflows[t]`, where
      `h` is the exit rate named by `exit_rate`. The engine derives `h` and
      adds it to the tree as a `kind: rate` node of that name; the inflows and
      `h` are the stock's parents. `outflows`, when given, are what `h` is
      derived *from* (`h = Σ outflows[t] / S[t-1]`), which keeps the identity
      checkable; without them `h` is implied from the stock itself and the
      identity closes by construction. They are never parents in this form:
      `h · S[t-1]` already is the outflow, and listing it twice would count
      the stall twice.

    Unknown keys are refused rather than ignored: a misspelled `outflow:`
    silently dropped would turn Form F into a pure accumulation, and the
    replayed stock would then grow by every unit that actually left.
    """

    model_config = {"extra": "forbid"}

    inflows: List[str] = Field(default_factory=list)
    outflows: List[str] = Field(default_factory=list)
    exit_rate: Optional[str] = None

    @property
    def form(self) -> str:
        return "rate" if self.exit_rate is not None else "flows"

    @property
    def paths(self) -> List[str]:
        """The stock's parents, in the order the DAG will list them: the
        players of the window decomposition (inflows first, then the outflows
        in Form F or the exit rate in Form R)."""
        if self.exit_rate is not None:
            return [*self.inflows, self.exit_rate]
        return [*self.inflows, *self.outflows]

    @property
    def exit_rate_source(self) -> Optional[str]:
        """How the engine derives the exit rate: from the declared `outflows`
        (the identity's residual stays checkable) or `implied` from the stock
        and its inflows (it closes by construction). None in Form F."""
        if self.exit_rate is None:
            return None
        return "outflows" if self.outflows else "implied"


class MetricDefinition(BaseModel):
    name: str
    description: Optional[str] = None
    # Where this node's own series comes from. **Optional on a `formula` node,
    # and only there** (roadmap 1.11a): its presence is the switch between two
    # genuinely different nodes.
    #
    # - **With a source** the node is *measured*. It is fetched like any other
    #   metric, the fit runs on the residual `y - formula(parents)`, the
    #   identity is checked against the fetched series at load, and
    #   `unexplained` means *the identity missed reality by this much*.
    # - **Without one** the node is *derived*: its series is computed from its
    #   parents at load, and `unexplained` is 0 **by construction** — nobody
    #   checked anything, because there was nothing to check it against.
    #
    # Those two zeros must never render alike, so `derived` below travels in
    # every payload and RCA labels the zero it publishes (`unexplained_status`).
    source: Optional[str] = None
    # Natural grain of the series: it is fetched, fitted, and attributed at
    # this grain, never below it. Finer flow/stock parents resample up to it.
    grain: str = "day"
    # Temporal aggregation kind: flows sum over time, stocks take the last
    # value, rates can never be auto-aggregated (recompute from components).
    kind: str = "flow"
    # The source emits a row only when something happened, so a period with no
    # row inside the loaded window is a **zero**, not an unloaded period
    # (GitHub #112: an event-count metric whose source had one event day
    # returned one row, and the trailing trim then clipped the whole day grain
    # to it). `kind: flow` only — a stock's absent period has a value nobody
    # returned and a rate's is undefined, and zero is a claim about neither.
    #
    # The declaration is a statement about the *source*, so it covers every
    # edge of the window: a source that emits nothing before its first event
    # emits nothing after its last for the same reason, and believing the
    # author at one edge and not the other would need a reason nobody has.
    # What it costs is stated in `docs/yaml-reference.md`: a stale feed on a
    # sparse metric reads as a run of zeros, and nothing downstream can tell
    # the two apart — the declaration is exactly the assertion that it is not
    # one. Every filled period is counted and named at load
    # (`GrainedData.sparse_fills`, `/meta`, `/health`, MCP `get_tree`), never
    # silently (rule 1). Where the metric is governed in dbt, prefer the
    # upstream `join_to_timespine` + `fill_nulls_with: 0`; on such a metric
    # this flag finds nothing to fill and records nothing.
    sparse: bool = False
    # What a `kind: rate` node is a rate *of*: the tree metric whose per-period
    # values weight it (roadmap 1.11b). Load-bearing, not decoration — a
    # window's rate is `Σnumerator / Σdenominator`, so this is what makes the
    # window aggregate `Σ(rate·den) / Σden` instead of an average of per-period
    # ratios, and what lets a period with a zero denominator drop out of both
    # sums rather than poisoning them.
    #
    # It is **not** a parent and adds no DAG edge: it says how the series
    # aggregates over time, not what causes it. Derived where unambiguous (a
    # `num / den` formula, an agreeing `dimensions[].weight`, a `bind` ratio
    # naming a tree metric); a rate that declares one nowhere is **warned**
    # about, never refused — some rates genuinely have no denominator (a median
    # page-load time is not `Σnum / Σden` for any pair of series), and no name
    # tells you which.
    denominator: Optional[str] = None
    # The third state of the field above (roadmap 1.11): **asked and answered —
    # this rate has no denominator.** `denominator: None` alone cannot say that;
    # it is also what "nobody has looked at this node yet" looks like, and the
    # two want opposite things from a reader. One is a gap to close, the other
    # is a finding to respect.
    #
    # So the answer is a *separate field whose presence is the answer and whose
    # value is the reason*: `no_denominator: "a median — not Σnum/Σden for any
    # pair of series"`. Two shapes were considered and rejected:
    #
    # - **A sentinel on `denominator` itself.** Against PyYAML, `denominator:
    #   none` is the string `'none'`, `denominator: null`/`~`/empty is `None`
    #   (indistinguishable from unset), and `denominator: no` is the *boolean*
    #   `False` — three near-identical spellings, three meanings. This repo is
    #   already scarred by that: the binding join key is `key` and not `on`
    #   because `on:` parses as `True` (see `_UniqueKeyLoader`).
    # - **`model_fields_set` to tell an explicit null from an absent one.** It
    #   does not survive `model_dump()`, and `/dag` serializes that way — which
    #   is exactly how `direction`'s default reached the browser as a
    #   declaration (C21). A plain field survives serialization, so every
    #   consumer can tell the two apart.
    #
    # The reason is required and may not be blank: an unexplained "there is
    # none" is an assertion nobody can check, and the whole value of the field
    # is that it carries the evidence to the next reader. It travels — into the
    # payload's `window_aggregate_reason`, into `breakdown doctor` — so the
    # argument is made once, in the tree, and read everywhere.
    no_denominator: Optional[str] = None
    # **This rate is a proportion: it lies in [0, 1] by construction** (roadmap
    # C26). Not a prior, not a plausibility band, and never inferred — it is a
    # fact about the metric's *definition*, and the what-if engine reads it as
    # a hard bound: a simulated value outside it is `non_physical` (impossible)
    # rather than `extrapolation` (unusual), on both sides, without consulting
    # history.
    #
    # It has to be declared because **nothing already in the tree implies it.**
    # C26 was filed believing `denominator` did — "a rate with a denominator is
    # a share of that denominator" — and it does not. `denominator` says only
    # how the rate aggregates over time (Σnum / Σden); the repo's own trees are
    # full of rates that declare one and legitimately exceed 1:
    # `average_order_value` (`denominator: order_count`, ~$182 an order) in
    # the bundled example, `avg_price`, `average_upsell_mrr`,
    # `sent_emails_per_contact`
    # ("a per-unit intensity, not a count"), `trial_days_active`. Reading a
    # ceiling off `denominator` would have printed "$182 per order is
    # impossible" on the default tree. Two other candidates fail on the same
    # counterexample: `format.style: percent` is presentation only and net
    # dollar retention is a percentage that is *supposed* to exceed 100%, and
    # `plausible` means plausible — a value outside a declared plausible band
    # is unusual, not impossible, which is exactly the distinction this field
    # exists to make.
    #
    # `None` and `False` both leave the node unbounded; only `True` asserts.
    # It is `Optional` rather than defaulting to `False` for C21's reason —
    # `model_dump()` cannot tell a default from a declaration, so an undeclared
    # node must serialize as undeclared.
    share: Optional[bool] = None
    sql: Optional[str] = None
    # How this node gets its series, when it does not inherit the tree-level
    # `provider`. A node is *bound* (this is set, or the tree provider serves
    # it) or *unbound* (priors only). Mutually exclusive with the legacy
    # top-level `sql` — see BindingSpec's docstring for why they differ.
    bind: Optional[BindingSpec] = None
    formula: Optional[str] = None
    parents: List[str] = Field(default_factory=list)
    priors: Dict[str, Prior] = Field(default_factory=dict)
    lags: Dict[str, int] = Field(default_factory=dict)
    # Declared direction of each parent's learned coefficient
    # (positive|negative). NOT a prior: the fit is unconstrained, but a
    # posterior that contradicts the declaration raises a diagnostic warning —
    # the classic failure being a scale-confounded level-on-level edge.
    expected_signs: Dict[str, str] = Field(default_factory=dict)
    seasonality: List[Seasonality] = Field(default_factory=list)
    trend: Optional[TrendConfig] = None
    # Known, dated changes to this node's own level, each a known 0/1
    # regressor with its own coefficient (roadmap S24; see `Intervention`).
    # Probabilistic and source nodes only: a formula node's identity has no
    # regressors, so the step happened to a parent and is declared there.
    interventions: List[Intervention] = Field(default_factory=list)
    # The date this node's current regime began (roadmap S24, design §3.3):
    # the fit uses only whole periods starting on or after it, so a history
    # with a regime change the author does not want to model (or declare as
    # an intervention) can be cut per node instead of tree-wide with
    # `--start-date`. `_enforce_fit_length` refuses a window this leaves too
    # short, with the same message as every other short fit.
    fit_start: Optional[datetime.date] = None
    # The observation model (roadmap S20): how the node's periods scatter
    # around the fitted mean. One of `LIKELIHOODS`, declared per node like
    # `kind`; the default is the constant-variance Gaussian every node had
    # before the field existed, so an undeclared node's fit does not move.
    # The alternatives keep the same additive mean, so every coefficient and
    # component reads as before; only the noise changes. See
    # `engine.model.fit_metric`.
    likelihood: str = "gaussian"
    # Cold-start declarations (trees with no data provider). `baseline` is the
    # asserted operating point of a source/probabilistic node (formula nodes
    # derive theirs from parents — declaring one is rejected); `plausible` is
    # the declared honesty band standing in for historical min/max.
    baseline: Optional[AssertedBaseline] = None
    plausible: Optional[PlausibleRange] = None
    # Declared slicing dimensions: name -> DimensionSpec (or the string
    # shorthand `region: customer__region`). Analysis-time only — never
    # affects fetching at startup, fitting, or tree attribution.
    dimensions: Dict[str, DimensionSpec] = Field(default_factory=dict)
    # UI display hint for the node card's big number; does not affect modeling.
    format: Optional[MetricFormat] = None
    # Which way is good news, for UI coloring only (never affects modeling or
    # attribution): "up_is_good" (growth metrics), "down_is_good" (costs,
    # tickets, time-to-X), or "neutral" (no judgment, gray). Note a
    # stored-negative flow like churn_mrr is up_is_good: moving toward zero
    # means less churn.
    #
    # `None` — the default — means the author did not say, and that is a
    # *different* statement from "up is good". It used to default to
    # `up_is_good`, and since `/dag` serializes with `model_dump()` the default
    # reached the browser indistinguishable from a declaration: an undeclared
    # metric rendered green for "improved" on a rise, which on `churn_arpu`
    # (rising cost per churned subscription, contributing 27% of the damage)
    # is a confident wrong claim. The UI's own `|| "up_is_good"` fallback could
    # never fire, because the payload was never missing the field. Undeclared
    # has to survive serialization for any renderer to be able to decline to
    # judge, so it does: the field is null, and the UI paints such a metric
    # like `neutral` — arrow and sign, no good/bad colour.
    direction: Optional[str] = None
    # Roadmap S26: this stock changes only through declared flows (see
    # `Accumulation`). Its parents are the identity's paths, set from this
    # block; an author lists them here, never under `parents:`.
    accumulates: Optional[Accumulation] = None
    # Set by the parser, never by an author: this node is the exit rate the
    # engine derives for the named Form R stock (`accumulates.exit_rate`).
    # A tree that writes it by hand is refused (`MetricTreeConfig`), because
    # the series it promises comes from the engine and from nowhere else.
    exit_rate_of: Optional[str] = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def derived(self) -> bool:
        """This node's series is computed from its parents, not fetched.

        A *computed* field rather than a plain one so it cannot drift from
        `source`, and so it survives `model_dump()` — which is exactly the
        point. `/dag` serializes definitions with `model_dump()`, and a fact the
        payload does not carry is a fact no renderer can act on: that is how an
        absent `direction` used to reach the browser as a confident claim. A
        derived node's `unexplained` is zero because nothing was measured, and
        every surface has to be able to say so.
        """
        return self.source is None

    @field_validator("grain")
    @classmethod
    def check_grain(cls, v: str) -> str:
        if v not in GRAINS:
            raise ValueError(f"grain must be one of {list(GRAINS)}, got '{v}'")
        return v

    @field_validator("kind")
    @classmethod
    def check_kind(cls, v: str) -> str:
        if v not in ("flow", "stock", "rate"):
            raise ValueError(f"kind must be one of ['flow', 'stock', 'rate'], got '{v}'")
        return v

    @model_validator(mode="after")
    def check_likelihood(self) -> "MetricDefinition":
        """Roadmap S20: a named few, each refused where it cannot mean anything."""
        if self.likelihood not in LIKELIHOODS:
            raise ValueError(
                f"Metric '{self.name}': likelihood must be one of {list(LIKELIHOODS)}, "
                f"got '{self.likelihood}'"
            )
        if self.likelihood == "gaussian":
            return self
        if self.formula:
            raise ValueError(
                f"Metric '{self.name}' declares `likelihood: {self.likelihood}` on a "
                "formula node. A formula node's fit is on the residual "
                "`observed - formula(parents)`, which is signed and centred on zero, "
                "so a likelihood for a non-negative quantity does not apply to it. "
                "Declare the likelihood on the fetched parents whose noise it "
                "describes, or drop it."
            )
        if self.likelihood == "negative_binomial" and self.kind == "rate":
            raise ValueError(
                f"Metric '{self.name}' declares `likelihood: negative_binomial` with "
                "`kind: rate`. A negative binomial is a distribution over whole-number "
                "counts and a rate is a ratio of two of them. Declare it on the count "
                "the rate is built from, or drop it."
            )
        return self

    @model_validator(mode="after")
    def check_accumulates(self) -> "MetricDefinition":
        """Roadmap S26: the rules on `accumulates:` that need only this node.

        Runs before every rule that reads `parents`, because it is what sets
        them: the identity's paths, in `Accumulation.paths` order, which is
        the order `list(dag.predecessors(name))` will return and so the axis
        of everything downstream.

        Everything refused here is a declaration that would mean something
        other than the identity. A learned coefficient (`priors`,
        `expected_signs`), a dated step (`interventions`) and a lag all
        describe a regression; this node has none, because the relation of a
        stock to its flows is bookkeeping, not an estimate. A second identity
        (`formula`) would compete with it. And a stock with no `source` would
        have to be *derived* from its flows, which needs the one number no
        flow carries: where it started.
        """
        acc = self.accumulates
        if acc is None:
            return self
        name = self.name
        if self.kind != "stock":
            raise ValueError(
                f"Metric '{name}' declares `accumulates` with `kind: {self.kind}`. "
                "Only a stock accumulates: its value is a level carried from one "
                "period to the next, changed by its flows. A flow is already a "
                "per-period amount, and a rate a ratio. Declare `kind: stock`, or "
                "drop `accumulates`."
            )
        if self.source is None:
            raise ValueError(
                f"Metric '{name}' declares `accumulates` but no `source`. The "
                "identity says how the stock changes, not where it started, so "
                "the engine needs the stock's own measured level: give it a "
                "`source`. (A running total nobody measures has no starting level "
                "to replay from.)"
            )
        if self.parents:
            raise ValueError(
                f"Metric '{name}' declares both `accumulates` and `parents` "
                f"{self.parents}. An accumulating stock's parents are its "
                "identity's paths (the inflows, and the outflows or the exit "
                "rate) and are set from `accumulates`; list them there only."
            )
        offenders = [
            field
            for field, present in (
                ("formula", self.formula is not None),
                ("lags", bool(self.lags)),
                ("priors", bool(self.priors)),
                ("expected_signs", bool(self.expected_signs)),
                ("interventions", bool(self.interventions)),
                ("baseline", self.baseline is not None),
            )
            if present
        ]
        if offenders:
            raise ValueError(
                f"Metric '{name}' declares `accumulates` with "
                f"`{'`, `'.join(offenders)}`. The stock's relation to its flows is "
                "an identity, not a regression: there is no coefficient for a "
                "prior or an expected sign, no regressor for a lag or a dated "
                "step, and a `formula` would be a second identity competing with "
                "the first. Declare the step or the lag on the flow it happened "
                "to, or drop `accumulates` and model the stock as a regression."
            )
        if self.likelihood != "gaussian":
            raise ValueError(
                f"Metric '{name}' declares `likelihood: {self.likelihood}` with "
                "`accumulates`. The stock's own fit is of its identity's residual "
                "(signed and centred on zero), so a likelihood for a non-negative "
                "quantity does not apply. Declare it on the flows whose noise it "
                "describes."
            )
        if not acc.inflows and not acc.outflows:
            raise ValueError(
                f"Metric '{name}' declares `accumulates` with no `inflows` and no "
                "`outflows`. A stock that changes through nothing is a constant; "
                "name the flows that move it."
            )
        if acc.exit_rate is not None and not acc.inflows:
            raise ValueError(
                f"Metric '{name}' declares an `exit_rate` with no `inflows`. Form R "
                "is `S[t] = S[t-1](1 - h[t]) + Σ inflows[t]`; with nothing flowing "
                "in, the stock only drains, its steady state is zero, and the "
                "decomposition has one path. Name the inflows, or use Form F "
                "(`outflows:` without `exit_rate`)."
            )
        if acc.exit_rate is not None and not _IDENTIFIER.match(acc.exit_rate):
            raise ValueError(
                f"Metric '{name}' names its exit rate '{acc.exit_rate}'. The engine "
                "adds a metric of that name to the tree, so it must be an "
                "identifier (letters, digits, underscores; not starting with a "
                "digit), like every other metric a formula can name."
            )
        named: Dict[str, List[str]] = {}
        for role, names in (
            ("inflows", acc.inflows),
            ("outflows", acc.outflows),
            ("exit_rate", [acc.exit_rate] if acc.exit_rate else []),
        ):
            for n in names:
                named.setdefault(n, []).append(role)
        repeated = {n: roles for n, roles in named.items() if len(roles) > 1}
        if repeated:
            detail = "; ".join(f"'{n}' in {' and '.join(r)}" for n, r in repeated.items())
            raise ValueError(
                f"Metric '{name}' names a flow more than once in `accumulates` "
                f"({detail}). Each flow enters the identity once, with one sign; "
                "a flow listed twice would be counted twice, and one listed as both "
                "an inflow and an outflow would cancel itself."
            )
        if name in named:
            raise ValueError(
                f"Metric '{name}' names itself in its own `accumulates` "
                f"({', '.join(named[name])}). The identity already carries the "
                "stock's previous level; its flows are other metrics."
            )
        # Rule 4's cap, checked here so a too-wide stock fails at load rather
        # than minutes into an RCA. Function-scope import for the reason
        # `Parser._validate_shapley_parents` gives: `engine` imports this module.
        from breakdown.engine.rca import MAX_ACCUMULATION_PATHS

        n_named = len(acc.inflows) + len(acc.outflows)
        if max(n_named, len(acc.paths)) > MAX_ACCUMULATION_PATHS:
            raise ValueError(
                f"Metric '{name}' declares too many flows in `accumulates`: "
                f"{n_named} inflows and outflows ({len(acc.paths)} paths), at most "
                f"{MAX_ACCUMULATION_PATHS} are supported. The window decomposition "
                "is an exact Shapley value over the paths, which enumerates every "
                "subset of them (O(2^n)). Sum some flows into an intermediate "
                "formula node first (`new_business = new_logos + expansions`) and "
                "name that node here; the identity is unchanged and the "
                "attribution stays exact."
            )
        self.parents = list(acc.paths)
        return self

    @model_validator(mode="after")
    def check_sparse_is_a_flow(self) -> "MetricDefinition":
        """`sparse` is refused on anything but a fetched `kind: flow` node.

        The flag says "an absent period is a zero". For a stock the absent
        period has a level the source did not return (forward-filling is the
        existing, warned policy; zero would assert the balance vanished); for
        a rate it is undefined by roadmap 1.11, and zero would assert the
        average was zero — the exact reading that rule exists to forbid. A
        derived node is never fetched, so there is nothing for it to fill.
        """
        if not self.sparse:
            return self
        if self.kind != "flow":
            raise ValueError(
                f"Metric '{self.name}' declares `sparse: true` with `kind: "
                f"{self.kind}`. `sparse` means an absent period is a zero, which "
                "is a claim only a flow can make: a stock's absent period has a "
                "level the source did not return, and a rate's is undefined. "
                "Drop `sparse`, or declare the metric as the `kind: flow` count "
                "it is."
            )
        if self.source is None:
            raise ValueError(
                f"Metric '{self.name}' declares `sparse: true` but no `source`. A "
                "node with no `source` is derived from its parents and never "
                "fetched, so there are no absent periods to fill; declare "
                "`sparse` on the fetched parent whose source is sparse instead."
            )
        return self

    @field_validator("direction")
    @classmethod
    def check_direction(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("up_is_good", "down_is_good", "neutral"):
            raise ValueError(
                f"direction must be one of ['up_is_good', 'down_is_good', 'neutral'], got '{v}'"
            )
        return v

    @model_validator(mode="after")
    def check_source_is_optional_only_on_a_formula(self) -> "MetricDefinition":
        """`source` may be omitted, and only to declare a **derived** node.

        Everything refused here is refused because it would be a fetch
        instruction on a node nothing fetches — an author writing one has the
        wrong model of what omitting `source` did, and silently ignoring it is
        how a tree ends up with a `bind:` block nobody ever executes.

        `lags` is the one refusal that is not about fetching. A lagged identity
        reads its parents from `lag` whole periods *before* the period it
        defines, so the first `lag` periods of the loaded window have no
        parent history to derive from. A fetched node simply has values there;
        a derived one would have to invent them or start short, and both are
        worse than saying so. Give such a node a `source`.
        """
        if self.source is not None:
            return self
        if self.exit_rate_of is not None:
            # Roadmap S26: the exit rate the engine derives for a Form R stock.
            # Its series comes from the stock and its flows at load
            # (`loading.derive_exit_rate`); built by the parser, never written.
            return self
        if self.formula is None:
            raise ValueError(
                f"Metric '{self.name}' declares no `source` and no `formula`, so "
                "there is no way for it to have a series at all. `source` may be "
                "omitted only on a formula node, which then derives its series "
                "from its parents."
            )
        offenders = [f for f in ("bind", "sql") if getattr(self, f) is not None]
        if offenders:
            raise ValueError(
                f"Metric '{self.name}' declares `{'`/`'.join(offenders)}` but no "
                "`source`. Those describe how to fetch a series, and a node with "
                "no `source` is derived from its parents and never fetched. Add a "
                "`source` to fetch it (and have the identity checked against the "
                f"fetched series), or drop `{'`/`'.join(offenders)}`."
            )
        if self.dimensions:
            raise ValueError(
                f"Metric '{self.name}' declares `dimensions` but no `source`. "
                "Slicing asks the provider for this metric grouped by a dimension, "
                "and a derived node has nothing to ask for. Slice its parents "
                "instead, or give it a `source`."
            )
        if self.lags:
            raise ValueError(
                f"Metric '{self.name}' declares `lags` but no `source`. A lagged "
                "identity defines period t from parents at t-lag, so the first "
                "lag period(s) of any loaded window have no parent history to "
                "derive from — the series would have to begin with invented "
                "values. Give it a `source`."
            )
        return self

    @model_validator(mode="after")
    def check_rate_denominator(self) -> "MetricDefinition":
        """Resolve what this rate is a rate *of*, from whatever already says so.

        One fact, three existing spellings, none of them authoritative — so
        this makes the node-level field authoritative and derives it where the
        answer is unambiguous. The near-miss is the argument: `churn_arpu`
        already declared `weight: churned_subscriptions`, its denominator, and
        the fetch path could not see it because the fact was filed under
        slicing.

        Derivation order, most explicit first:

        1. the author's own `denominator:`;
        2. the denominator of a `formula: "num / den"`;
        3. an existing `dimensions[].weight`, when every dimension agrees.

        (A `bind:` ratio naming a tree metric is the fourth, and lives in
        `Parser._validate_denominators` because it needs the full node set.)

        Then the node-level fact flows *down* into `dimensions[].weight`, so
        the blend weights and the window aggregate cannot disagree about the
        same ratio. A rate that resolves to nothing is left alone and warned
        about tree-wide — see `Parser._validate_denominators` — unless it
        declares `no_denominator`, which is the author saying the search is
        over. That claim is checked against the same three sources: if any of
        them *does* name a denominator, the node is refused rather than
        silently believed, because one of the two statements is wrong and the
        parser cannot know which.
        """
        if self.no_denominator is not None and not self.no_denominator.strip():
            raise ValueError(
                f"Metric '{self.name}' declares an empty `no_denominator`. The "
                "field's value is the *reason* this rate has none, and it is "
                "the whole point of writing it: it is what stops the question "
                "being re-opened by the next reader, and it is what the "
                "payload and `breakdown doctor` report in place of a "
                'denominator. Give the reason, e.g. `no_denominator: "a '
                'median — not Σnum / Σden for any pair of series"`.'
            )
        if self.kind != "rate":
            for field in ("denominator", "no_denominator"):
                if getattr(self, field) is not None:
                    raise ValueError(
                        f"Metric '{self.name}' declares `{field}` but "
                        f"`kind: {self.kind}`. A denominator says how a *rate* "
                        "aggregates over time (a window's rate is Σnumerator / "
                        "Σdenominator); a flow sums and a stock takes its last "
                        f"value, so neither has one — nor a stated absence of "
                        f"one. Declare `kind: rate`, or drop the `{field}`."
                    )
            if self.share is not None:
                raise ValueError(
                    f"Metric '{self.name}' declares `share` but "
                    f"`kind: {self.kind}`. A share is a proportion of a whole, "
                    "which is a rate; a flow sums over time and a stock takes "
                    "its last value, and neither is bounded by 1. Declare "
                    "`kind: rate`, or drop the `share`."
                )
            return self

        if self.denominator is not None and self.no_denominator is not None:
            raise ValueError(
                f"Rate metric '{self.name}' declares both `denominator: "
                f"{self.denominator}` and `no_denominator`. They are opposite "
                "answers to one question — what this rate is a rate *of* — and "
                "the second one is not a comment on the first. Keep the "
                "denominator if it can be established, or drop it and keep the "
                "reason it cannot."
            )

        if self.denominator is None:
            m = _SIMPLE_RATIO.match(self.formula or "")
            if m and m.group(2) in self.parents:
                self._adopt_denominator(m.group(2), f"the `formula: {self.formula}`")

        if self.denominator is None:
            weights = sorted({s.weight for s in self.dimensions.values() if s.weight})
            if len(weights) == 1:
                self._adopt_denominator(weights[0], "a `dimensions[].weight`")
            elif len(weights) > 1:
                raise ValueError(
                    f"Rate metric '{self.name}' has dimensions declaring "
                    f"different `weight`s ({', '.join(weights)}), so what the "
                    "rate is a rate *of* is ambiguous. One ratio has one "
                    "denominator: declare `denominator:` on the metric and drop "
                    "the disagreeing weights."
                )

        if self.denominator == self.name:
            raise ValueError(
                f"Rate metric '{self.name}' declares itself as its own "
                "`denominator`. The denominator is the metric a window's rate is "
                "weighted by (Σnumerator / Σdenominator); a rate divided by "
                "itself weights nothing."
            )

        for key, spec in self.dimensions.items():
            if spec.weight is None:
                spec.weight = self.denominator
            elif self.denominator is not None and spec.weight != self.denominator:
                raise ValueError(
                    f"Dimension '{key}' on rate metric '{self.name}' declares "
                    f"`weight: {spec.weight}`, but the metric's `denominator` is "
                    f"'{self.denominator}'. They are the same fact — what the "
                    "rate is a rate of — and disagreeing would blend the slices "
                    "with one belief and aggregate the window with another. "
                    "Declare it once, on the metric."
                )
        return self

    def _adopt_denominator(self, den: str, source: str) -> None:
        """Take a derived denominator, unless the node already said it has none.

        The derivation sources are *evidence*, and `no_denominator` is a claim
        about that evidence — so evidence that contradicts the claim is a parse
        error rather than a winner. Silently adopting would overrule the author;
        silently believing would compute the disclosed fallback while the tree
        holds everything needed for the real aggregate. Naming the source is
        what makes the error actionable: exactly one of the two is wrong, and
        the author is the only one who can say which.
        """
        if self.no_denominator is not None:
            raise ValueError(
                f"Rate metric '{self.name}' declares `no_denominator` "
                f"({self.no_denominator!r}), but {source} already says its "
                f"denominator is '{den}'. One of the two is wrong: drop the "
                "`no_denominator` if the ratio is real, or drop what names the "
                "denominator if it is not."
            )
        self.denominator = den

    @model_validator(mode="after")
    def check_unique_parents(self) -> "MetricDefinition":
        # Parent order is the axis order of `beta`/`beta_raw`, and the DAG holds
        # one edge per (parent, child) — so a name listed twice makes
        # `defn.parents` one entry longer than `list(dag.predecessors(name))`.
        # Everything that reads a coefficient positionally off the definition
        # (the node card's per-parent `beta_raw[i]`, for one) then reads the
        # wrong axis for every parent after the repeat.
        seen: Dict[str, int] = {}
        for parent in self.parents:
            seen[parent] = seen.get(parent, 0) + 1
        repeated = ", ".join(f"'{p}' {n} times" for p, n in seen.items() if n > 1)
        if repeated:
            raise ValueError(
                f"Metric '{self.name}' lists parent {repeated} in {self.parents}. "
                "Parent order is the axis order of the learned coefficients, and "
                "the DAG keeps one edge per parent, so a repeat shifts every "
                "later parent's coefficient by one place. List each parent once."
            )
        return self

    @model_validator(mode="after")
    def check_unique_seasonality_names(self) -> "MetricDefinition":
        # Each entry's name becomes the name of its Fourier coefficients in the
        # model (`sin_<name>_h1`, `cos_<name>_h1`, …). Two entries sharing one
        # collide there, and the sampler's complaint arrives at fit time naming
        # a variable the author never wrote.
        seen: Dict[str, int] = {}
        for s in self.seasonality:
            seen[s.name] = seen.get(s.name, 0) + 1
        repeated = sorted(name for name, n in seen.items() if n > 1)
        if repeated:
            raise ValueError(
                f"Metric '{self.name}' declares the seasonality name "
                f"{', '.join(repr(n) for n in repeated)} more than once. Each "
                "entry's name names its own Fourier coefficients "
                "(`sin_<name>_h1`, `cos_<name>_h1`), so two entries sharing a "
                "name collide in the model and the fit fails with a variable-name "
                "error that never mentions the tree. Name each component "
                "distinctly (e.g. 'weekly' and 'yearly')."
            )
        return self

    @model_validator(mode="after")
    def check_interventions(self) -> "MetricDefinition":
        """Roadmap S24. The rules `step_change_design.md` §4.1 lists, checked
        at parse time so a fit never fails naming a variable the author did
        not write.

        Refused on a formula node: the identity has no regressors, and a
        term added to its residual fit would size a step in the *residual* —
        a claim about the identity missing reality by a dated amount, which
        is not what anyone declaring a price flip means. The step happened
        to a parent; declare it there.

        Names are unique among the node's parents *and* interventions, since
        both are keys of `expected_signs` and both name a coefficient.

        A date that is not aligned to the node's grain **warns and snaps** to
        the containing period: a Wednesday step on a weekly node is a
        partial-period effect the author should date to the period start
        (the engine fits the whole week as on). Refusing would be the
        stricter reading; warning is the one that lets a tree authored at day
        grain and later coarsened still load, with the lint on the log and
        the snapped date on every payload.
        """
        if not self.interventions:
            return self
        if self.formula is not None:
            raise ValueError(
                f"Metric '{self.name}' declares `interventions` on a formula node. "
                "A formula is an exact identity with no regressors to add a step "
                "to; the step happened to one of its parents "
                f"{self.parents} — declare the intervention on that parent."
            )
        seen: Dict[str, int] = {}
        for iv in self.interventions:
            seen[iv.name] = seen.get(iv.name, 0) + 1
        repeated = sorted(n for n, k in seen.items() if k > 1)
        if repeated:
            raise ValueError(
                f"Metric '{self.name}' declares the intervention name "
                f"{', '.join(repr(n) for n in repeated)} more than once. Each name "
                "is its own coefficient (`beta_intervention_<name>`) and its own "
                "`expected_signs` key; name each intervention distinctly."
            )
        clash = sorted(seen.keys() & set(self.parents))
        if clash:
            raise ValueError(
                f"Metric '{self.name}' declares intervention(s) {clash} with the "
                "same name as one of its parents. Parents and interventions share "
                "the `expected_signs` namespace and both name a coefficient, so the "
                "two would be indistinguishable on every payload; rename the "
                "intervention (e.g. 'tier_2_flip' rather than 'price')."
            )
        for iv in self.interventions:
            for label, value in (("date", iv.date), ("until", iv.until)):
                if value is None:
                    continue
                ts = pd.Timestamp(value)
                snapped = floor_period(ts, self.grain)
                if snapped != ts:
                    logger.warning(
                        "Intervention '%s' on metric '%s': %s=%s is not aligned to the "
                        "node's %s grain and snaps to the period starting %s. The fit "
                        "treats that whole period as on; a step that began mid-period "
                        "is a partial-period effect — date it to the period start if "
                        "that is what you mean.",
                        iv.name,
                        self.name,
                        label,
                        value,
                        self.grain,
                        snapped.date(),
                    )
        return self

    @model_validator(mode="after")
    def check_expected_signs(self) -> "MetricDefinition":
        if not self.expected_signs:
            return self
        if self.formula is not None:
            raise ValueError(
                f"Metric '{self.name}' declares `expected_signs` on a formula "
                "node; a formula is an exact identity with no learned "
                "coefficients to check."
            )
        # An intervention's coefficient is a learned direction too (roadmap
        # S24): a declared price rise that the fit reads as a fall is the same
        # class of finding as a contradicted parent sign.
        allowed = set(self.parents) | {iv.name for iv in self.interventions}
        for key, value in self.expected_signs.items():
            if key not in allowed:
                raise ValueError(
                    f"expected_signs key '{key}' on metric '{self.name}' must be "
                    f"one of the metric's parents {self.parents}"
                    + (
                        f" or interventions {[iv.name for iv in self.interventions]}."
                        if self.interventions
                        else "."
                    )
                )
            if value not in ("positive", "negative"):
                raise ValueError(
                    f"expected_signs['{key}'] on metric '{self.name}' must be "
                    f"'positive' or 'negative', got '{value}'."
                )
        return self

    @model_validator(mode="after")
    def warn_grain_relative_seasonality(self) -> "MetricDefinition":
        # Seasonality periods are in grain steps: `period: 7` means weekly on
        # a daily node but 7 months on a monthly one. Warn when a non-day node
        # declares a classic day-grain period.
        if self.grain != "day":
            for s in self.seasonality:
                if s.period in (7, 30, 365):
                    logger.warning(
                        "Metric '%s': seasonality period %d at grain '%s' spans "
                        "%d %ss — periods are in grain steps; check this is intended.",
                        self.name,
                        s.period,
                        self.grain,
                        s.period,
                        self.grain,
                    )
        return self

    @model_validator(mode="after")
    def warn_rate_shaped_name_inheriting_flow(self) -> "MetricDefinition":
        # `kind` defaults to `flow`, which is silently wrong for a ratio: flows
        # sum when resampled, and the sum of a month of daily conversion rates
        # is meaningless. The default is also invisible — a tree that declares
        # nothing looks deliberate — so the only signal that a rate was never
        # classified is its name.
        #
        # Deliberately a warning, not an error. This is a naming heuristic and
        # a legitimate flow can match it (`orders_per_day` really does sum), so
        # refusing to parse would be worse than the bug. Writing `kind: flow`
        # explicitly is the escape hatch: the check only fires when `kind` was
        # left at its default, which is exactly the "never thought about it"
        # case it exists to catch.
        if "kind" not in self.model_fields_set and _RATE_SHAPED_NAME.search(self.name):
            logger.warning(
                "Metric '%s' has a ratio-shaped name but no `kind`, so it "
                "inherits `kind: flow` — it will be SUMMED when resampled to a "
                "coarser grain, and the sum of a month of daily ratios is not "
                "that month's ratio. Declare `kind: rate` (or `kind: flow` "
                "explicitly if it really is additive).",
                self.name,
            )
        return self

    @field_validator("format", mode="before")
    @classmethod
    def coerce_format(cls, v: Any) -> Any:
        # shorthand: `format: currency` is `format: {style: currency}`
        if isinstance(v, str):
            return {"style": v}
        return v

    @field_validator("baseline", mode="before")
    @classmethod
    def coerce_baseline(cls, v: Any) -> Any:
        # shorthand: `baseline: 1200` is `baseline: {low: 1200, high: 1200}`
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return {"low": float(v), "high": float(v)}
        return v

    @model_validator(mode="after")
    def check_baseline(self) -> "MetricDefinition":
        # A formula node's baseline is derived per-draw from its parents so
        # the identity holds by construction; an asserted one could contradict
        # it, so it is rejected rather than silently ignored.
        if self.baseline is not None and self.formula is not None:
            raise ValueError(
                f"Metric '{self.name}' declares `baseline` on a formula node; "
                "formula baselines are derived from parents (the identity must "
                "hold), so an asserted baseline is not allowed."
            )
        return self

    @field_validator("trend", mode="before")
    @classmethod
    def coerce_trend(cls, v: Any) -> Any:
        # Back-compat: `trend: linear` is shorthand for `{type: linear}`.
        if isinstance(v, str):
            if v != "linear":
                raise ValueError(f"Unsupported trend type: {v}. Must be 'linear'.")
            return {"type": "linear"}
        return v

    @model_validator(mode="after")
    def check_formula(self) -> "MetricDefinition":
        if self.formula is None:
            return self
        validate_formula(self.formula)
        missing = referenced_names(self.formula) - set(self.parents)
        if missing:
            raise ValueError(f"Formula references metrics not listed in parents: {missing}")
        return self

    @model_validator(mode="after")
    def check_priors(self) -> "MetricDefinition":
        allowed = {"coefficient", *self.parents}
        for key in self.priors:
            if key not in allowed:
                raise ValueError(
                    f"Prior key '{key}' on metric '{self.name}' must be 'coefficient' "
                    f"or one of the metric's parents {self.parents}."
                )
        return self

    @field_validator("dimensions", mode="before")
    @classmethod
    def coerce_dimensions(cls, v: Any) -> Any:
        # shorthand: `region: customer__region` is `region: {source: ...}`
        if isinstance(v, dict):
            return {
                key: ({"source": val} if isinstance(val, str) else val) for key, val in v.items()
            }
        return v

    @model_validator(mode="after")
    def check_dimensions(self) -> "MetricDefinition":
        for key, spec in self.dimensions.items():
            if not _IDENTIFIER.match(key):
                raise ValueError(
                    f"Dimension name '{key}' on metric '{self.name}' must be an "
                    "identifier (letters, digits, underscores; not starting with "
                    "a digit)."
                )
            if self.kind != "rate" and spec.weight is not None:
                raise ValueError(
                    f"Dimension '{key}' on metric '{self.name}' declares `weight`, "
                    "which is only meaningful for rate metrics (it supplies the "
                    "blend shares of the sliced rate)."
                )
            if self.kind == "rate" and spec.weight is None:
                # A blended rate needs weights to recompose from slices, and
                # they are the same fact as the node's `denominator` —
                # `check_rate_denominator` has already run and pushed it down,
                # so reaching here means the rate declares its denominator
                # nowhere at all — including the case where it declares
                # `no_denominator`, which is an answer to the *aggregation*
                # question and no help at all to this one. A *sliced* rate
                # cannot proceed without a real denominator: blending slices
                # needs a weight per slice, and there is nothing to guess from.
                raise ValueError(
                    f"Dimension '{key}' on rate metric '{self.name}' needs a "
                    "`denominator` on the metric (the tree metric whose sliced "
                    "shares weight each slice's rate, and whose per-period values "
                    "aggregate the rate over a window). It defaults from a "
                    "`num / den` formula's denominator, which this metric does "
                    "not have."
                    + (
                        " `no_denominator` does not stand in for one: a rate "
                        "that genuinely has no denominator has nothing to blend "
                        "its slices by, so it cannot declare dimensions."
                        if self.no_denominator is not None
                        else ""
                    )
                )
        return self

    @model_validator(mode="after")
    def check_bind(self) -> "MetricDefinition":
        if self.bind is None:
            return self
        if self.bind.where:
            # `where` is import-only (roadmap 2.17). The discriminator is
            # structural and needs no cleverness: manifest bindings live in
            # `BridgeResult.bindings` and never pass through YAML, so a `where`
            # arriving on a `MetricDefinition` was written by hand.
            raise ValueError(
                f"Metric '{self.name}' declares `bind.where`, which is populated "
                "by the dbt importer and cannot be written by hand. `bind.sql` "
                "already expresses every hand-written filter — and unlike a "
                "`where:` key it is dialect-explicit, owned by you, and still "
                "checked by `breakdown doctor`'s grain claim:\n"
                "    bind:\n"
                "      sql: SELECT * FROM analytics.fct_orders WHERE is_food_order\n"
                "      grain_key: order_id\n"
                "      ..."
            )
        if self.sql is not None:
            raise ValueError(
                f"Metric '{self.name}' declares both `sql` and `bind`. They are "
                "two different contracts: top-level `sql` returns the finished "
                "series (`date, value`) for the warehouse provider, while "
                "`bind.sql` is a relation the binding then aggregates. Keep one."
            )
        # A ratio is never a flow: it cannot be summed over time, which is
        # exactly what `kind: flow` licenses `resample_up` to do.
        if self.bind.agg == "ratio" and self.kind != "rate":
            raise ValueError(
                f"Metric '{self.name}' binds `agg: ratio` but declares "
                f"`kind: {self.kind}`. A ratio is a rate — declare `kind: rate` "
                "so it is never summed or gap-filled as though it were a flow."
            )
        if self.kind == "rate" and self.bind.agg == "sum":
            raise ValueError(
                f"Rate metric '{self.name}' binds `agg: sum`. Summing a rate is "
                "definitionally wrong; use `agg: ratio` with a `numerator` and "
                "`denominator`, or recompute the rate in a `bind.sql` relation."
            )
        return self

    @model_validator(mode="after")
    def check_lags(self) -> "MetricDefinition":
        # With `formula`, lags declare a cohort-aligned lagged identity:
        # A[t] = f(each parent shifted back by its lag, in grain steps) —
        # e.g. conversions[t] = trial_starts[t-14] * cohort_rate[t].
        if not self.lags:
            return self
        parent_set = set(self.parents)
        for key, value in self.lags.items():
            if key not in parent_set:
                raise ValueError(
                    f"Lag key '{key}' on metric '{self.name}' must be one of the "
                    f"metric's parents {self.parents}."
                )
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(
                    f"Lag for '{key}' on metric '{self.name}' must be an integer >= 1, "
                    f"got {value!r}."
                )
        return self


class MetricTreeConfig(BaseModel):
    # The tree's identity as a document (title/owner/period/goal). Optional in
    # both directions: a tree with no `tree:` block is exactly as valid as it
    # was before the block existed, and because this model ignores extra keys,
    # a tree carrying one already loads on builds that predate it.
    tree: Optional[TreeMeta] = None
    provider: DataProviderConfig = Field(default_factory=DataProviderConfig)
    metrics: List[MetricDefinition]

    @model_validator(mode="after")
    def check_unique_metric_names(self) -> "MetricTreeConfig":
        """A metric name is a node's identity in the DAG, so it must be unique
        (roadmap C6).

        Without this the two passes in `_build_dag` merge the definitions
        instead of refusing them: the last one wins `nodes[name]["definition"]`
        while **both** definitions' edges are added, so
        `list(dag.predecessors(name))` — the axis order of `beta`/`beta_raw` —
        returns the union while `priors`, `lags` and `expected_signs` were
        validated against only the survivor's `parents`. Every declared prior
        then lands on the wrong axis or falls back to `Normal(0, 1)`, and the
        fetch loop overwrites one metric's series with the other's. Nothing
        raises and nothing warns.

        There is no reading under which the author meant that, so this refuses
        rather than picking a merge strategy. It runs before any DAG is built.
        """
        positions: Dict[str, List[int]] = {}
        for i, metric in enumerate(self.metrics, start=1):
            positions.setdefault(metric.name, []).append(i)
        duplicated = {name: at for name, at in positions.items() if len(at) > 1}
        if not duplicated:
            return self
        detail = "; ".join(
            f"'{name}' is defined {len(at)} times, at positions "
            f"{', '.join(str(i) for i in at)} of `metrics:` "
            f"(sources: {', '.join(repr(self.metrics[i - 1].source) for i in at)})"
            for name, at in duplicated.items()
        )
        raise ValueError(
            f"Duplicate metric name in this tree: {detail}. A metric's name is "
            "its identity in the DAG: two definitions sharing one would collapse "
            "into a single node carrying the union of both definitions' parents, "
            "while only the last definition's priors, lags and expected_signs "
            "are validated — so declared priors land on the wrong coefficient "
            "and one definition's data overwrites the other's. Rename one, or "
            "merge them into a single definition."
        )

    @model_validator(mode="before")
    @classmethod
    def refuse_handwritten_exit_rates(cls, data: Any) -> Any:
        """`exit_rate_of` is the parser's mark on a node it built, never an
        author's (roadmap S26). Read off the raw mapping, because the model
        cannot tell a value the parser set from one a YAML file supplied."""
        metrics = data.get("metrics") if isinstance(data, dict) else None
        for m in metrics or []:
            if isinstance(m, dict) and "exit_rate_of" in m:
                raise ValueError(
                    f"Metric '{m.get('name')}' declares `exit_rate_of`, which the "
                    "engine sets on the exit rate it derives for a Form R stock "
                    "and which cannot be written by hand. Name the exit rate in "
                    "the stock's `accumulates: {exit_rate: <name>}` instead; the "
                    "engine adds the node and its series."
                )
        return data

    @model_validator(mode="after")
    def add_derived_exit_rates(self) -> "MetricTreeConfig":
        """Add the exit-rate node of every Form R stock (roadmap S26).

        The node is a `kind: rate` with the stock as its denominator, read one
        period back (`S[t-1]`, `loading.EXIT_RATE_DENOMINATOR_LAG`), so its
        window value is `Σ outflow / Σ S[t-1]`: the share of the opening
        stock that left. It is undefined in a period that opened empty
        (roadmap S21 fits through such a period; a window aggregate drops it).

        It has no parents. That is the claim Form R makes and the reason it is
        worth declaring: the exit rate is exogenous to the stock it drains, so
        when it moves, it is a root, not a consequence. Giving it parents of
        its own (a regression of the exit rate on staffing, say) is a coherent
        extension and is refused for now — see `docs/yaml-reference.md`.

        A name that collides with a declared metric is refused, not merged:
        the author's metric would be silently replaced by the engine's series,
        or the reverse.
        """
        declared = {m.name: m for m in self.metrics}
        claimed: Dict[str, str] = {}
        added = []
        for m in self.metrics:
            acc = m.accumulates
            if acc is None or acc.exit_rate is None:
                continue
            h = acc.exit_rate
            if h in declared:
                raise ValueError(
                    f"Metric '{m.name}' names its exit rate '{h}', which is already a "
                    "metric in this tree. The engine derives the exit rate's series "
                    "and adds the node itself, so the name must be new: a declared "
                    f"'{h}' would be replaced by the engine's series, or would "
                    "replace it. Rename one. (To use a rate you already measure, "
                    "model the stock as a regression on it instead.)"
                )
            if h in claimed:
                raise ValueError(
                    f"Metrics '{claimed[h]}' and '{m.name}' both name their exit rate "
                    f"'{h}'. Each stock's exit rate is its own series (its outflow "
                    "over its own opening level); give each a distinct name."
                )
            claimed[h] = m.name
            source = (
                f"Σ {' + '.join(acc.outflows)} / {m.name}[t-1]"
                if acc.outflows
                else f"({m.name}[t-1] + Σ inflows − {m.name}[t]) / {m.name}[t-1]"
            )
            added.append(
                MetricDefinition(
                    name=h,
                    description=(
                        f"Exit rate of '{m.name}', derived by the engine: the share "
                        f"of the stock open at the start of each {m.grain} that left "
                        f"during it, {source}."
                    ),
                    grain=m.grain,
                    kind="rate",
                    denominator=m.name,
                    exit_rate_of=m.name,
                    format=MetricFormat(style="percent", decimals=1),
                )
            )
        self.metrics.extend(added)
        return self

    @model_validator(mode="after")
    def check_accumulation_needs_data(self) -> "MetricTreeConfig":
        """Roadmap S26: no `accumulates` under `provider: none`. The identity
        replays the stock from its measured level, and a Form R exit rate is
        derived from measured series; a cold-start tree has neither."""
        if self.provider.type != "none":
            return self
        declared = [m.name for m in self.metrics if m.accumulates is not None]
        if declared:
            raise ValueError(
                f"Metric(s) {declared} declare `accumulates` under `provider: none`. "
                "The identity is replayed from the stock's measured level, and an "
                "exit rate is derived from measured series; a cold-start tree has "
                "neither. Declare the stock as a source with a `baseline` instead."
            )
        return self

    @model_validator(mode="after")
    def check_interventions_need_data(self) -> "MetricTreeConfig":
        """Roadmap S24, design §5: no interventions under `provider: none`.

        A cold-start tree has no series, so a declared step has nothing to be
        sized against — the coefficient would be the prior restated, a belief
        draw wearing a fitted coefficient's name. The mode is not earning
        surface (roadmap, 2026-08-05), so this refuses rather than
        half-supporting it.
        """
        if self.provider.type != "none":
            return self
        declared = [m.name for m in self.metrics if m.interventions]
        if declared:
            raise ValueError(
                f"Metric(s) {declared} declare `interventions` under `provider: none`. "
                "A cold-start tree has no series to size a step against, so the "
                "coefficient could only restate its prior; interventions need a data "
                "provider."
            )
        return self

    @model_validator(mode="after")
    def check_duckdb_nodes_are_bound(self) -> "MetricTreeConfig":
        """Roadmap 2.2: the `duckdb` provider serves `bind:` blocks, nothing else.

        It is the CSV on-ramp to the per-node binding contract (2.9), not a
        second `sql:`-returning-`date, value` provider: the same twelve lines
        that bind a node to a warehouse table bind it to an export, so the
        grain claim, declared dimensions and ratio decomposition all hold on
        day one and the tree moves to a warehouse by changing `provider:`.

        A legacy top-level `sql` is refused here rather than ignored, with the
        pointer at `bind.sql`, because the two are different contracts
        (`BindingSpec`'s docstring): `sql` returns the finished series, while
        `bind.sql` is a relation — one row per `grain_key` — the binding then
        aggregates. Handing the first to the second would produce a wrong
        shape at startup instead of a sentence at parse.
        """
        if self.provider.type != "duckdb":
            return self
        legacy = [m.name for m in self.metrics if m.sql is not None]
        if legacy:
            raise ValueError(
                f"Metric(s) {legacy} declare a top-level `sql` under `provider: duckdb`. "
                "That is the `warehouse` provider's contract (a query returning the "
                "finished `date, value` series); the duckdb provider serves `bind:` "
                "blocks. Move the query under `bind.sql` as a *relation* — one row "
                "per `grain_key`, with a `time_column` and the column to aggregate — "
                "and declare `grain_key`, `time_column` and `agg` beside it:\n"
                "    bind:\n"
                "      sql: SELECT * FROM orders WHERE status != 'test'\n"
                "      grain_key: order_id\n"
                "      time_column: created_at\n"
                "      agg: sum\n"
                "      measure: quantity"
            )
        unbound = [m.name for m in self.metrics if not m.derived and m.bind is None]
        if unbound:
            raise ValueError(
                f"Metric(s) {unbound} declare no `bind:` under `provider: duckdb`. Every "
                "fetched node needs one: `relation` (a file stem in `data_dir`, e.g. "
                "`orders` for orders.csv) or an inline `bind.sql` relation, plus "
                "`grain_key`, `time_column` and `agg`. A formula node without a `source` "
                "is derived from its parents and needs none."
            )
        return self

    @model_validator(mode="after")
    def check_relation_names(self) -> "MetricTreeConfig":
        """The two binding rules that depend on the provider (grill
        2026-10-05 H2, L2).

        An unquoted `relation` with spaces is a file stem under `duckdb`
        (`Orders Export.csv`), matched against the folder when the fetcher is
        built, and a mistake everywhere else — a warehouse has no table by
        that spelling, and the failure would otherwise be a syntax error out
        of a generated query at startup. `date_format` is how a CSV's text
        becomes a date; a warehouse column already has a type, so declaring it
        there is refused rather than silently ignored.
        """
        duckdb = self.provider.type == "duckdb"
        for m in self.metrics:
            bind = m.bind
            if bind is None:
                continue
            rel = bind.relation
            if (
                not duckdb
                and rel is not None
                and any(c.isspace() for c in rel)
                and not _QUOTED_IDENTIFIER.match(rel)
            ):
                raise ValueError(
                    f"Metric '{m.name}': binding relation '{rel}' looks like SQL rather "
                    "than a table reference; use `sql:` for an inline relation, or "
                    "quote it as one identifier if that really is the table's name."
                )
            if bind.date_format is not None and not duckdb:
                raise ValueError(
                    f"Metric '{m.name}' declares `bind.date_format`, which applies to "
                    "`provider: duckdb` only (it parses the text of a CSV time column). "
                    f"Under provider '{self.provider.type}' the column already has a "
                    "type; drop `date_format`, or cast the column in `bind.sql`."
                )
        return self


class _UniqueKeyLoader(yaml.SafeLoader):
    """`SafeLoader` that refuses duplicate keys in a mapping.

    PyYAML keeps the last of two identical keys and says nothing, which is the
    same defect as a duplicate metric name one level down: `priors:` declaring
    `signups:` twice silently drops one prior, and a repeated `dimensions:`
    entry silently drops a dimension. Both read as declared in the file.

    The check compares **constructed** keys, so it also catches YAML 1.1's
    trap: a bare `on:` resolves to the boolean `True` and therefore collides
    with a `true:` in the same mapping (see `BindingDimension.key`). When the
    two keys were written differently, the message says so.
    """

    def construct_mapping(self, node: Any, deep: bool = False) -> Dict[Any, Any]:
        seen: Dict[Any, Tuple[str, int]] = {}
        for key_node, _ in node.value:
            # Only scalars can be tree keys; `<<` is YAML's merge key, which is
            # legitimately repeatable.
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            line = key_node.start_mark.line + 1
            if key in seen:
                first_text, first_line = seen[key]
                aka = ""
                if first_text != key_node.value:
                    aka = (
                        f" ('{first_text}' and '{key_node.value}' are one key: "
                        f"YAML 1.1 resolves both to {key!r})"
                    )
                raise ValueError(
                    f"Duplicate key '{key_node.value}' at line {line}, already "
                    f"set at line {first_line}{aka}. YAML keeps only the last of "
                    "two identical keys, so the earlier one — a prior, a lag, a "
                    "dimension — would be dropped with no error at all. Delete "
                    "or rename one."
                )
            seen[key] = (key_node.value, line)
        return super().construct_mapping(node, deep=deep)


class Parser:
    def __init__(self, yaml_content: str):
        self.config = self._parse_yaml(yaml_content)
        self.dag = self._build_dag()

    def _parse_yaml(self, content: str) -> MetricTreeConfig:
        data = yaml.load(content, Loader=_UniqueKeyLoader)
        return MetricTreeConfig(**data)

    def _build_dag(self) -> nx.DiGraph:
        # Each node carries its validated MetricDefinition under the
        # "definition" key: dag.nodes[name]["definition"].formula etc.
        G = nx.DiGraph()

        for metric in self.config.metrics:
            G.add_node(metric.name, definition=metric)

        for metric in self.config.metrics:
            for parent in metric.parents:
                if parent not in G:
                    raise ValueError(
                        f"Parent metric '{parent}' not found for metric '{metric.name}'"
                    )
                G.add_edge(parent, metric.name)

        if not nx.is_directed_acyclic_graph(G):
            cycles = list(nx.simple_cycles(G))
            raise ValueError(f"Metric tree contains cycles: {cycles}")

        self._validate_grains(G)
        self._validate_accumulations(G)
        self.derivation_order = self._derivation_order(G)
        # Two inventories, because they are two different facts and one list
        # could only be read as the weaker of them (roadmap 1.11):
        # `rates_denominator_unanswered` is the lint — nobody has said what
        # these rates are rates *of* — and `rates_denominator_none` is the
        # settled finding, name -> the author's reason. A node in the second is
        # not work outstanding, and nothing may report it as though it were.
        self.rates_denominator_unanswered, self.rates_denominator_none = (
            self._validate_denominators(G)
        )
        self._validate_dimension_weights(G)
        self._validate_shapley_parents(G)
        self._validate_goal(G)
        return G

    @staticmethod
    def _validate_denominators(G: nx.DiGraph) -> Tuple[List[str], Dict[str, str]]:
        """Resolve and check every rate's denominator; inventory the rest.

        Returns `(unanswered, answered_none)` — the rates nobody has said
        anything about, and the rates whose author has said there is no
        denominator and why. **They are returned separately because they are
        different facts**: the first is a gap in the tree, the second is a
        finding about the world. Handing back one list would leave every
        consumer to re-derive the distinction or, more likely, not to.

        The last derivation source lives here rather than on `MetricDefinition`
        because it needs the full node set: a `bind:` ratio names its
        denominator as a provider-side *column*, which is authoritative about
        the ratio but says nothing about the tree — unless the column happens
        to be the name of a metric in this tree, in which case it is
        unambiguous and free.

        Then the checks. A denominator has to be a metric this engine can
        actually sum over the rate's own periods, so:

        - it must exist in the tree (a typo would silently disable the
          weighting rather than fail);
        - it may not be a rate itself (rates do not sum — that is the whole
          reason this field exists);
        - it may not be coarser than the rate, and must nest, so `Σ den` can be
          formed over exactly the rate's periods.

        A rate that resolves to nothing is **warned**, once, with the whole
        list — not refused. It cannot be mandatory, and the reason survived the
        2026-08-13 sweep that took this repo's own trees from 43 rates without
        a denominator to 8: those 8 are ones that legitimately have none, not a
        backlog. Four are mean durations whose cohort the tree does not carry,
        three are ratios over a base that is not a metric there, and
        `page_speed` is a **median**, which is not `Σnum / Σden` for any pair of
        series at all. Refusing them would force an author to invent a
        denominator, and a wrong denominator computes a confident wrong number
        where none computes a disclosed fallback.

        Those eight now say so on the node (`no_denominator: "<reason>"`), and
        that is why the warning below only counts the *unanswered* ones: a
        warning that fires on a settled question trains its reader to ignore it,
        and it was telling the author of a median to add a denominator — advice
        that cannot be followed.
        """
        missing: List[str] = []
        answered: Dict[str, str] = {}
        for name in G.nodes:
            defn = G.nodes[name]["definition"]
            if defn.kind != "rate":
                continue
            if defn.denominator is None and defn.bind is not None:
                # A `bind` ratio's denominator is a column; adopt it only when
                # it is also a metric here, which makes it unambiguous.
                if defn.bind.agg == "ratio" and defn.bind.denominator in G:
                    if defn.no_denominator is not None:
                        # Same rule as the node-level derivations, for the same
                        # reason: the binding is evidence, `no_denominator` is a
                        # claim about the evidence, and a contradiction is the
                        # author's to resolve rather than the parser's.
                        raise ValueError(
                            f"Rate metric '{name}' declares `no_denominator` "
                            f"({defn.no_denominator!r}), but its `bind` is a "
                            f"ratio over '{defn.bind.denominator}', which is a "
                            "metric in this tree — so a denominator does exist. "
                            "Drop the `no_denominator`, or bind the rate some "
                            "other way if that ratio is not what it measures."
                        )
                    defn.denominator = defn.bind.denominator
                    for spec in defn.dimensions.values():
                        if spec.weight is None:
                            spec.weight = defn.denominator
            den = defn.denominator
            if den is None:
                if defn.no_denominator is not None:
                    answered[name] = defn.no_denominator
                else:
                    missing.append(name)
                continue
            if den not in G:
                raise ValueError(
                    f"Rate metric '{name}' declares denominator '{den}', which is "
                    "not a metric in the tree. The denominator names the metric "
                    "whose per-period values weight this rate over a window "
                    "(Σnumerator / Σdenominator), so it has to be one this tree "
                    "carries a series for."
                )
            dfn = G.nodes[den]["definition"]
            if dfn.kind == "rate":
                raise ValueError(
                    f"Rate metric '{name}' declares denominator '{den}', which is "
                    "itself `kind: rate`. Rates cannot be summed, and a window's "
                    "rate is Σnumerator / Σdenominator — so a rate's denominator "
                    "must be a flow or a stock."
                )
            if is_finer(defn.grain, dfn.grain):
                raise ValueError(
                    f"Rate metric '{name}' (grain '{defn.grain}') declares "
                    f"denominator '{den}' at coarser grain '{dfn.grain}'. The "
                    "denominator supplies one weight per period of the rate, and "
                    "a coarser series cannot be split down to them."
                )
            if is_finer(dfn.grain, defn.grain) and not nests_in(dfn.grain, defn.grain):
                raise ValueError(
                    f"Rate metric '{name}' (grain '{defn.grain}') declares "
                    f"denominator '{den}' at grain '{dfn.grain}', which does not "
                    f"nest in '{defn.grain}' (weeks straddle month boundaries), so "
                    "its per-period weights cannot be formed."
                )
        if missing:
            logger.warning(
                "%d rate metric(s) declare no `denominator`, so a window over them "
                "is reported as the plain average of the per-period ratios rather "
                "than Σnumerator / Σdenominator, and a period whose denominator is "
                "zero cannot be told from one the source never returned: %s. "
                "Declare `denominator: <metric>` on each (it is what a "
                "`dimensions[].weight` already says, where one exists) — or, if "
                'this rate genuinely has none, `no_denominator: "<why>"`, which '
                "settles the question rather than leaving it open.",
                len(missing),
                ", ".join(sorted(missing)),
            )
        return sorted(missing), dict(sorted(answered.items()))

    @staticmethod
    def _validate_shapley_parents(G: nx.DiGraph) -> None:
        """A formula node's parents are enumerated in coalitions by
        `compute_shapley`, which refuses more than `MAX_SHAPLEY_PARENTS` of
        them. That refusal is the chokepoint no direct library caller can walk
        around, but by the time it fires the author is minutes into an RCA — so
        the same limit is checked here, where a too-wide node surfaces at tree
        load and in `breakdown doctor`.

        The parents counted are `list(G.predecessors(name))`, the same call the
        engine makes, so the two can't disagree about the number.

        The constant is imported here rather than at module scope because
        `breakdown.engine.model` imports `MetricDefinition` from this module: a
        top-level import would be circular (verified — it raises ImportError on
        `import breakdown.parser`). A function-scope import costs nothing on the
        boot path either way — `engine.model` is already imported at module
        scope by `breakdown.api.main`, and it keeps `pymc`/`arviz` inside its
        own functions (roadmap C14), so reaching it from here loads no part of
        the inference stack.
        """
        from breakdown.engine.model import MAX_SHAPLEY_PARENTS

        for name in G.nodes:
            defn = G.nodes[name]["definition"]
            if defn.formula is None:
                continue
            n = len(list(G.predecessors(name)))
            if n > MAX_SHAPLEY_PARENTS:
                raise ValueError(
                    f"Formula node '{name}' has too many parents for exact "
                    f"Shapley attribution: {n} parents, at most "
                    f"{MAX_SHAPLEY_PARENTS} are supported (the coalition "
                    "enumeration is O(2^n), so each extra parent doubles the "
                    "work). Split the node into intermediate sums — group some "
                    "parents under their own formula node and make that node the "
                    "parent here — which preserves the identity and keeps every "
                    "attribution exact."
                )

    def _validate_goal(self, G: nx.DiGraph) -> None:
        """Resolve `tree.goal` against the tree (needs the full node set).

        Two rules, both about a claim the author cannot check by eye:

        - `goal.metric` must name a metric here. A goal pointing at a metric
          that doesn't exist would show as a permanently blank card on the
          index, which reads as "no progress yet" rather than "typo".
        - `goal.direction` defaults from the named metric's own `direction`
          when the metric *declares* one — `direction` is null when the author
          did not say, so undeclared cannot masquerade as a declaration here or
          anywhere downstream. Declaring both and disagreeing is an error: one
          of the two is telling the reader the wrong thing about which way is
          winning, and guessing which would be worse than stopping.
        """
        meta = self.config.tree
        goal = meta.goal if meta else None
        if goal is None:
            return
        if goal.metric not in G:
            raise ValueError(
                f"tree.goal.metric '{goal.metric}' is not a metric in this tree "
                f"(known: {', '.join(sorted(G.nodes))})."
            )
        defn = G.nodes[goal.metric]["definition"]
        declared = defn.direction is not None
        implied = {"up_is_good": "up", "down_is_good": "down"}.get(defn.direction)
        if goal.direction is None:
            # `neutral` implies nothing, so a goal on a neutral metric must say
            # which way it is trying to move — there is no sane default.
            if declared and implied is None:
                raise ValueError(
                    f"tree.goal names metric '{goal.metric}', which declares "
                    "`direction: neutral`, so no goal direction can be inferred. "
                    "Declare `tree.goal.direction: up` or `down`."
                )
            goal.direction = implied if declared else "up"
        elif declared and implied is not None and goal.direction != implied:
            raise ValueError(
                f"tree.goal.direction is '{goal.direction}' but metric "
                f"'{goal.metric}' declares `direction: {defn.direction}`. "
                "They disagree about which way is winning; declare one or make "
                "them agree."
            )

    @staticmethod
    def _validate_dimension_weights(G: nx.DiGraph) -> None:
        """A rate dimension's `weight` must name another tree metric, at the
        rate's own grain (needs the full node set, so it can't live on
        MetricDefinition).

        The grain check is C12: it used to live only in the API's slice
        handler, so a tree parsed clean, booted clean, served the whole-tree
        RCA clean — and failed the first time anyone clicked a rate's *slice
        by* row. Both definitions are in hand right here, one loop above the
        edge-grain rules that already do this cross-node work.

        Deliberately stricter than `_validate_denominators`, which accepts a
        denominator at a *finer, nesting* grain — the window aggregate
        resamples the weight up (`weights_for`), but the sliced blend has no
        resampling and pairs weight rows to rate rows by date label, so a
        finer weight would simply never match. Since `dimensions[].weight`
        defaults *from* `denominator`, the two rules meet exactly here: a
        finer-nesting denominator stays legal on a rate that only aggregates,
        and becomes a parse error the moment the rate declares `dimensions` —
        which is the moment the slice path becomes reachable."""
        for name in G.nodes:
            defn = G.nodes[name]["definition"]
            for dim_name, spec in defn.dimensions.items():
                if spec.weight is None:
                    continue
                if spec.weight not in G:
                    raise ValueError(
                        f"Dimension '{dim_name}' on metric '{name}' declares "
                        f"weight '{spec.weight}', which is not a metric in the "
                        "tree."
                    )
                wdefn = G.nodes[spec.weight]["definition"]
                if wdefn.grain != defn.grain:
                    raise ValueError(
                        f"Rate '{name}' (grain '{defn.grain}') declares dimension "
                        f"'{dim_name}' with weight '{spec.weight}' at grain "
                        f"'{wdefn.grain}'. Slicing blends per-slice rates by the "
                        "weight's value in each period, so the weight must share "
                        f"the rate's grain. Provide '{spec.weight}' at "
                        f"'{defn.grain}', or drop `dimensions` from '{name}' — a "
                        "finer denominator is fine for the window aggregate, "
                        "which resamples; the sliced blend does not."
                    )

    @staticmethod
    def _validate_grains(G: nx.DiGraph) -> None:
        """Cross-node grain rules (need both edge endpoints, so they can't
        live on MetricDefinition): a parent may never be coarser than its
        child, and a finer parent must be auto-aggregatable up to the child's
        grain — flow/stock kinds whose grain nests in the child's, and never a
        binding whose aggregation is non-additive."""
        for parent, child in G.edges:
            pdefn = G.nodes[parent]["definition"]
            cdefn = G.nodes[child]["definition"]
            pg, cg = pdefn.grain, cdefn.grain
            if is_finer(cg, pg):
                raise ValueError(
                    f"Metric '{child}' (grain '{cg}') has parent '{parent}' at "
                    f"coarser grain '{pg}'. A parent may not be coarser than its "
                    f"child — downward disaggregation is undefined. Declare "
                    f"'{child}' at '{pg}' or provide '{parent}' at '{cg}'."
                )
            if is_finer(pg, cg):
                if pdefn.kind == "rate":
                    raise ValueError(
                        f"Metric '{child}' (grain '{cg}') has rate parent "
                        f"'{parent}' at finer grain '{pg}'. Rates cannot be "
                        f"aggregated automatically; declare '{parent}' at grain "
                        f"'{cg}', recomputed from its components at that grain."
                    )
                if pdefn.bind is not None and pdefn.bind.is_non_additive:
                    raise ValueError(
                        f"Metric '{child}' (grain '{cg}') has parent '{parent}' "
                        f"at finer grain '{pg}' bound with "
                        f"`agg: {pdefn.bind.agg}`, which is not re-aggregable: "
                        f"summing {pg}-grain distinct counts does not give the "
                        f"{cg}-grain distinct count. Declare '{parent}' at grain "
                        f"'{cg}' so it is counted once over the whole period."
                    )
                if not nests_in(pg, cg):
                    raise ValueError(
                        f"Metric '{child}' (grain '{cg}') has parent '{parent}' "
                        f"at grain '{pg}', which does not nest in '{cg}' (weeks "
                        f"straddle month boundaries). Declare '{parent}' at "
                        f"'{cg}' instead."
                    )

    @staticmethod
    def _validate_accumulations(G: nx.DiGraph) -> None:
        """Roadmap S26: the `accumulates:` rules that need the full node set.

        Every named flow is a `kind: flow` metric of this tree. A stock's
        identity adds per-period amounts to a level; a stock or a rate in
        that sum is a unit error the parser *can* see, unlike the one it
        cannot (cases against units, `docs/yaml-reference.md`), which the
        load-time check catches by the residual it leaves.

        A Form R stock's `outflows` are not its parents, so the grain rules
        `_validate_grains` applies to every edge are applied to them here:
        the exit rate is formed at the stock's grain, and a coarser outflow
        cannot be split down to it.
        """
        for name in G.nodes:
            defn = G.nodes[name]["definition"]
            acc = defn.accumulates
            if acc is None:
                continue
            for role, flows in (("inflow", acc.inflows), ("outflow", acc.outflows)):
                for f in flows:
                    if f not in G:
                        raise ValueError(
                            f"Metric '{name}' names {role} '{f}' in `accumulates`, "
                            "which is not a metric in the tree."
                        )
                    fdefn = G.nodes[f]["definition"]
                    if fdefn.kind != "flow":
                        raise ValueError(
                            f"Metric '{name}' names {role} '{f}' in `accumulates`, "
                            f"which is `kind: {fdefn.kind}`. The identity adds "
                            "per-period amounts to a level, so every inflow and "
                            "outflow must be a `kind: flow` (an amount per period, "
                            "summed over coarser periods). A rate belongs in "
                            "`exit_rate`, which the engine derives; a stock cannot "
                            "flow into another."
                        )
                    if role == "outflow" and acc.exit_rate is not None:
                        fg, sg = fdefn.grain, defn.grain
                        if is_finer(sg, fg) or (is_finer(fg, sg) and not nests_in(fg, sg)):
                            raise ValueError(
                                f"Metric '{name}' (grain '{sg}') derives its exit rate "
                                f"from outflow '{f}' at grain '{fg}'. The exit rate is "
                                f"formed per {sg}, so the outflow must be at that grain "
                                "or a finer one that nests in it."
                            )
                        if fdefn.bind is not None and fdefn.bind.is_non_additive and fg != sg:
                            raise ValueError(
                                f"Metric '{name}' (grain '{sg}') derives its exit rate "
                                f"from outflow '{f}', bound at grain '{fg}' with "
                                f"`agg: {fdefn.bind.agg}`, which cannot be summed up to "
                                f"a {sg}. Declare '{f}' at grain '{sg}'."
                            )

    @staticmethod
    def _derivation_order(G: nx.DiGraph) -> List[str]:
        """The order in which the loader computes every derived series.

        A derived formula node needs its parents first, which topological
        order gives. A derived exit rate (roadmap S26) needs its stock's
        *inflows and outflows*, and only the inflows are its stock's parents —
        not its own — so the DAG's order does not promise them. This builds
        the data-dependency graph instead (a derived node depends on what its
        series is computed from) and sorts that. A cycle in it would be a
        series defined in terms of itself, which no order can compute: say so
        here rather than as a missing column at load.
        """
        deps = nx.DiGraph()
        for name in G.nodes:
            deps.add_node(name)
            defn = G.nodes[name]["definition"]
            if not defn.derived:
                continue
            if defn.exit_rate_of is not None:
                stock = G.nodes[defn.exit_rate_of]["definition"]
                needs = [*stock.accumulates.inflows, *stock.accumulates.outflows]
            else:
                needs = list(G.predecessors(name))
            for n in needs:
                deps.add_edge(n, name)
        if not nx.is_directed_acyclic_graph(deps):
            cycles = list(nx.simple_cycles(deps))
            raise ValueError(
                f"Derived series depend on themselves: {cycles}. An exit rate is "
                "computed from its stock's flows, so none of those flows may be "
                "derived from the exit rate in turn."
            )
        return [n for n in nx.topological_sort(deps) if G.nodes[n]["definition"].derived]

    def get_metric(self, name: str) -> Optional[MetricDefinition]:
        if name not in self.dag:
            return None
        return self.dag.nodes[name]["definition"]

    def get_topological_order(self) -> List[str]:
        return list(nx.topological_sort(self.dag))
