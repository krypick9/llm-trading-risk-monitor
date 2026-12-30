"""Three fixed scenarios: `normal`, `stress` and `replay-extreme`.

These are CHOSEN, reasonable settings, not calibrated fits. The Phase-0 matrix
(2 regimes x 2 depths x 3 paths = 12 scenarios) is collapsed to the three the
experiment actually needs: a calm baseline, a volatile one in which the LP
retreats, and one replay of a real crash day. Depth is a single fixed
mini-market value per scenario.

sigma/jump values are in the right ballpark for 1-minute BTC but are not claimed
to match any specific day. bg_half_spread is a HALF-spread, so the quoted spread
is twice it; it is set so the quoted spread lands near the ~1-tick spread real
BTCUSDT shows (8.8e-7 relative at a $100k price), not fitted.

DEPTH -- why bg_depth_btc is 0.604 and not 0.5
----------------------------------------------
`bg_depth_btc` is what the LP QUOTES inside the +-0.10% band. What the record
reports is what is still there at the END of the step, after the minute's flow
has eaten into it, and that is consistently about 84% of the quoted figure:

    quoted 0.500 -> measured near depth 0.4188   (83.8%)
    quoted 0.604 -> measured near depth 0.5116   (84.7%)

The shortfall is multiplicative, so it is consumption and LP inventory taper,
not a band mis-specification. It matters because the one market statistic that
survives rescaling is turnover, volume per unit of visible book -- absolute
depth and volume both shrink with the market, their ratio does not. Against
real Bybit (48.5423 BTC/min over 123.0057 BTC near depth = 0.3946):

    quoted 0.500 -> turnover 0.4764   (+21% too fragile)
    quoted 0.604 -> turnover 0.3926   (-0.5%)

Quoting 0.604 lands measured turnover on the real value. It is NOT free, and
the trade-off is the reason this note exists. Paired over 12 seeds x 600 steps,
same seeds both sides (`t` on the per-seed difference):

    moment            0.5      0.604    real     t      verdict
    turnover        0.4687    0.3856   0.3946  -40.5   much better
    kurtosis       16.9876   12.0921  10.6      -1.4   better
    vol clustering  0.2525    0.1873   0.275    -2.0   worse
    impact R^2      0.1125    0.0835   0.36     -5.4   worse
    volume/min      0.1968    0.1974  48.5423    1.6   unchanged
    rel spread    3.04e-06  3.03e-06  8.8e-07    --    unchanged
    flat minutes      5.50%    5.28%   3.8%      --    unchanged

A deeper book absorbs a given trade with less price movement, which is exactly
why impact weakens: the two are opposite ends of one dial, not independent
knobs. 0.604 is kept because turnover is the only anchor that survives
rescaling -- absolute depth and volume both shrink with the market, their ratio
does not -- and because impact R^2 is 3-4x too low at BOTH settings, so neither
supports an absolute impact claim and the regression does not change what the
model may be used for.

What it does NOT cost is Phase-1 power. Share of accounts liquidated, 12 paired
seeds: replay-extreme at 5x 0.110 -> 0.095 (t=-1.6), at 10x 0.297 -> 0.295
(t=-1.0), stress at 5x 0.025 -> 0.023 (t=-1.0). None significant.

What it does shift is bad debt, by about a third: 486 -> 306 on replay-extreme
at 5x and 3,274 -> 2,164 at 10x.

RE-MEASURED after the LP/maker crossing fix -- these replace everything above
-----------------------------------------------------------------------------
The figures above are kept as the record of why 0.604 was chosen. They include
trades between the LP and the makers that no longer happen (12% of volume), and
without those 0.604 no longer lands on the anchor. 12 paired seeds x 600 steps:

    moment            0.5      0.604    real     t
    turnover        0.4035    0.3314   0.3946  -47.2
    kurtosis         11.92     12.15  10.6       0.1
    vol clustering  0.2635    0.1695   0.275    -4.6
    impact R^2      0.1643    0.1396   0.36     -2.7
    hourly vol      0.0041    0.0034   0.0026   -8.7
    near depth      0.4311    0.5249   0.492    84.9
    flat minutes      6.83%     6.81%  3.8%     -0.1

0.5 is now closer on turnover, clustering and impact, 0.604 on hourly vol and
near depth. Crash outcomes: share of accounts liquidated does not differ (0.108 ->
0.095 on replay-extreme at 5x, 0.298 -> 0.295 at 10x, 0.025 -> 0.023 on stress);
bad debt does at 10x (3,370 -> 2,196, t=-4.3). Depth is an OPEN TEAM DECISION and
must be fixed before Phase 1: changing it means re-running every baseline.
"""

from .config import Scenario

SCENARIOS = {
    "normal": Scenario(
        name="normal",
        regime="normal",
        sigma_hourly=0.0026,
        jump_rate_per_hour=0.85,
        jump_mean=-0.0017,
        jump_std=0.0007,
        bg_depth_btc=0.604,   # see DEPTH note in the module docstring
        bg_half_spread=4.4e-07,   # half-spread -> ~1 tick quoted spread
        bg_walkaway=False,
        vol_cluster_rho=0.95,
        vol_cluster_vov=0.7,
    ),
    "stress": Scenario(
        name="stress",
        regime="stress",
        sigma_hourly=0.0043,
        jump_rate_per_hour=0.75,
        jump_mean=-0.0019,
        jump_std=0.0005,
        bg_depth_btc=0.604,   # see DEPTH note in the module docstring
        bg_half_spread=4.4e-07,   # half-spread -> ~1 tick quoted spread
        bg_walkaway=True,
        vol_cluster_rho=0.97,
        vol_cluster_vov=0.9,
        # optional endogenous-stress trigger: one scheduled -5% index shock
        # near the middle of the run. Set shock_frac=None to disable.
        shock_frac=0.5,
        shock_return=-0.05,
    ),
    # A real crash day instead of a scheduled synthetic shock. Restored after
    # review: this is the project's only empirical stress event.
    #
    # The stored path is now 1,440 minutes starting 2025-10-10 12:00 UTC, and
    # the worst minute is 559 (-5.00%), leaving 880 minutes after it. It used to
    # be 600, which left 40. Rebuild it with
    # data/scripts/extend_replay_extreme.py.
    #
    # The reason for extending it was that a cascade's SECOND round -- accounts
    # put under water by the first round of forced selling -- lands in the
    # minutes after the worst tick, so 40 minutes looked too few to measure it.
    # MEASURED, and the answer is no: 8 seeds at 10x median leverage give 42.5
    # liquidations up to the crash, 2.2 in the 40 minutes after it, and exactly
    # ZERO beyond that, identically at 299 and 899 steps. The old window was not
    # truncating a cascade.
    #
    # Why there is no late round: on this path the worst one-minute return and
    # the global price MINIMUM are the same minute, 559. Prices recover from
    # there and never revisit the low (minute 1200 is -6.74% against a -8.66%
    # trough), so no account that survived the trough is put under water later.
    # A second round would need a second trough, and this day does not have one.
    #
    # The longer path is kept anyway, for two reasons that are not this one: the
    # aftermath is now measured rather than assumed, and the recovery leg is
    # real data a Phase-2 intervention or a Phase-3 detector can be tested on.
    #
    # Note for anyone tempted by the obvious shortcut: lowering replay_offset
    # does NOT buy aftermath. The offset decides where in the stored path a run
    # STARTS, so it buys pre-crash calm and leaves the post-crash minutes
    # exactly as scarce. Only more data fixes a truncated recovery.
    #
    # With offset 300 the crash lands at step 259. Run it long enough to hold
    # the aftermath; n_steps <= 1439 - replay_offset.
    #   python run.py --scenario replay-extreme --steps 899
    "replay-extreme": Scenario(
        name="replay-extreme",
        regime="stress",
        # sigma_hourly is still used by the flow's volatility-excitement
        # normaliser and the LP walkaway test, so it keeps a stress value even
        # though the index path itself comes from data.
        sigma_hourly=0.0043,
        jump_rate_per_hour=0.0,      # the real path carries its own jumps
        jump_mean=0.0,
        jump_std=0.0,
        bg_depth_btc=0.604,   # see DEPTH note in the module docstring
        bg_half_spread=4.4e-07,
        bg_walkaway=True,
        use_replay=True,
        replay_regime="extreme",
        replay_offset=300,
    ),
}


def get_scenario(name: str) -> Scenario:
    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario {name!r}; choose from {list(SCENARIOS)}")
    return SCENARIOS[name]
