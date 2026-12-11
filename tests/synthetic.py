"""Synthetic datasets shared across test modules."""

import numpy as np
import pandas as pd

#: The bars the posterior-agreement tests (S25 marginalized level, S8 local
#: linear trend, S21 undefined periods) hold two samplers of one model to, in
#: combined Monte-Carlo standard errors. One place, because they are one policy.
#:
#: Means at 4. Tail quantiles (5% and 95%) at 5, because their MCSE estimate
#: at 500 draws is itself noisy and tends to come out small, and each test
#: makes about thirty such comparisons. Measured 2026-12-07 on S21's test over
#: six seeds: the largest |z| of any comparison was 1.5–3.2 per seed, and the
#: one that failed CI (sigma_obs's 5% quantile, 4.2 on Linux at seed 3, 3.2
#: on macOS) was 0.2–0.9 at every other seed, so a chance tail, not a
#: disagreement. A real disagreement moves the same quantity at every seed,
#: and is investigated, never re-seeded.
AGREE_MEAN_SE = 4.0
AGREE_TAIL_SE = 5.0


def win(ref, an):
    """Window kwargs for run_rca/shapley_attribution, whose window arguments
    are keyword-only (the reference pair is optional and defaults)."""
    return {
        "reference_start": ref[0],
        "reference_end": ref[1],
        "analysis_start": an[0],
        "analysis_end": an[1],
    }


def generate_mock_data(n_days: int = 100, seed: int = 42) -> pd.DataFrame:
    """Generate a correlated mock dataset for the jaffle-shop metric tree."""
    rng = np.random.default_rng(seed=seed)
    dates = pd.date_range(start="2024-01-01", periods=n_days)

    # sessions (root)
    daily_sessions = (
        5000
        + np.cumsum(rng.normal(0, 100, n_days))
        + 500 * np.sin(2 * np.pi * np.arange(n_days) / 7)
    )

    # order_count = ~10% of sessions + noise
    order_count = 0.1 * daily_sessions + rng.normal(0, 10, n_days)

    # average_order_value = 50 + noise
    average_order_value = 50 + rng.normal(0, 2, n_days)

    # revenue = order_count * average_order_value + noise
    revenue = order_count * average_order_value + rng.normal(0, 100, n_days)

    return pd.DataFrame(
        {
            "date": dates,
            "daily_sessions": daily_sessions,
            "order_count": order_count,
            "average_order_value": average_order_value,
            "revenue": revenue,
        }
    )


# --- Accumulating stocks (roadmap S26) ---------------------------------------
#
# Deterministic weekly worlds for `accumulates:`. The pipeline is Appendix A.1
# of `knowledge/time_and_correlated_causes_design.md`: arrivals split between
# fast deals (70% exit a week, including the week they arrive) and slow ones
# (15%); a stall divides every exit probability by 1.6. The surge world keeps
# the exits and multiplies the arrivals instead. Seeded noise on arrivals, so a
# bootstrap has something to resample.

ACC_START = "2024-01-01"  # a Monday: week periods start on Mondays
ACC_WEEKS = 60
ACC_STALL = (40, 46)  # weeks [40, 46): the planted window
ACC_BURN_IN = 60


def pipeline_world(
    *, stall: float = 1.0, surge: float = 1.0, writeoff: float = 0.0, seed: int = 7
) -> pd.DataFrame:
    """Weekly `leads`, `closed_deals`, `open_deals`, plus `fast_exits` and
    `slow_exits` (the two classes' exits, so Form F can have two outflows).

    `stall` divides exit probabilities and `surge` multiplies arrivals over
    `ACC_STALL`. `writeoff` removes that many open deals in the stall's first
    week *outside* every declared flow, to plant a residual.
    """
    rng = np.random.default_rng(seed)
    on, off = ACC_STALL
    classes = [(0.5, 0.7), (0.5, 0.15)]
    maxage = 300
    openc = [np.zeros(maxage) for _ in classes]
    rows = []
    # A burn-in, so week 0 opens at the steady state rather than empty.
    for t in range(-ACC_BURN_IN, ACC_WEEKS):
        active = on <= t < off
        lam = 50.0 * (surge if active else 1.0) + rng.normal(0, 2.0)
        stretch = stall if active else 1.0
        exits = []
        for k, (share, p) in enumerate(classes):
            o = np.r_[lam * share, openc[k][:-1]]
            ex = o * (p / stretch)
            exits.append(ex.sum())
            openc[k] = o - ex
        if writeoff and t == on:
            total = sum(o.sum() for o in openc)
            openc = [o * (1 - writeoff / total) for o in openc]
        if t >= 0:
            rows.append((lam, exits[0], exits[1], sum(o.sum() for o in openc)))
    arr = np.array(rows)
    dates = pd.date_range(ACC_START, periods=ACC_WEEKS, freq="7D")
    return pd.DataFrame(
        {
            "date": dates,
            "leads": arr[:, 0],
            "fast_exits": arr[:, 1],
            "slow_exits": arr[:, 2],
            "closed_deals": arr[:, 1] + arr[:, 2],
            "open_deals": arr[:, 3],
        }
    )


def acc_week(i: int) -> str:
    """The Monday starting week `i` of the accumulation worlds."""
    return str((pd.Timestamp(ACC_START) + pd.Timedelta(weeks=i)).date())


def acc_windows(ref=(32, 40), an=ACC_STALL):
    """`run_rca` window kwargs over whole weeks `[a, b)` of the worlds."""

    def last_day(i: int) -> str:
        return str((pd.Timestamp(ACC_START) + pd.Timedelta(weeks=i, days=-1)).date())

    return win((acc_week(ref[0]), last_day(ref[1])), (acc_week(an[0]), last_day(an[1])))


class FrameFetcher:
    """A fetcher serving the columns of one wide frame, by source name."""

    def __init__(self, frame: pd.DataFrame):
        self.frame = frame

    def fetch_metric(self, metric_name, start_date, end_date, grain="day", kind="flow", **_):
        df = self.frame[["date", metric_name]].copy()
        df.attrs["source_rows"] = len(df)
        return df


def load_world(yaml_text: str, frame: pd.DataFrame):
    """`(parser, data)` for a tree over `frame`, through the real loader, so
    every load-time derivation and check runs as it does under `serve`."""
    from breakdown.loading import fetch_all_metrics
    from breakdown.parser import Parser

    parser = Parser(yaml_text)
    data = fetch_all_metrics(
        parser,
        FrameFetcher(frame),
        "mock",
        str(frame["date"].min().date()),
        str(frame["date"].max().date()),
    )
    return parser, data
