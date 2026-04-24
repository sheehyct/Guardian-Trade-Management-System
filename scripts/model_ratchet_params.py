"""
Model ratchet parameter behavior for SLR and GOL.

Compares sl_trail_ratio and max_ratchets values by simulating price moves
and showing how much profit each configuration locks in at the stop level.

Usage:
    uv run python scripts/model_ratchet_params.py
"""

import math


def model_instrument(
    name: str,
    tick_size: float,
    tick_value: float,
    ratchet_step: int,
    breakeven_threshold: int,
    breakeven_buffer: int,
    default_sl_ticks: int,
    sl_trail_ratios: list[float],
    max_ratchets_values: list[int | None],  # None = uncapped
    move_scenarios_ticks: list[int],
) -> None:
    """Model ratchet behavior for an instrument across parameter combinations."""
    step_price = ratchet_step * tick_size
    step_dollars = ratchet_step * tick_value
    be_buffer_price = breakeven_buffer * tick_size
    be_buffer_dollars = breakeven_buffer * tick_value
    initial_sl_dollars = default_sl_ticks * tick_value

    print(f"\n{'='*80}")
    print(f" {name}")
    print(f"{'='*80}")
    print(f"  tick_size={tick_size}  tick_value=${tick_value:.2f}")
    print(f"  ratchet_step={ratchet_step} ticks = ${step_price:.4f} price = ${step_dollars:.2f}/contract")
    print(f"  breakeven_threshold={breakeven_threshold} ticks ({breakeven_threshold * tick_size:.4f} price)")
    print(f"  breakeven_buffer={breakeven_buffer} ticks = ${be_buffer_price:.4f} price = ${be_buffer_dollars:.2f}/contract")
    print(f"  initial_sl={default_sl_ticks} ticks = ${initial_sl_dollars:.2f}/contract risk")

    # Table 1: SL price at each ratchet step for different sl_trail_ratios
    print(f"\n--- SL Locked Profit per Ratchet Step ($/contract) ---")
    print(f"{'Step':>5} {'MFE($)':>8} {'MFE($/c)':>9}", end="")
    for ratio in sl_trail_ratios:
        print(f" {'SLR='+str(ratio):>10}", end="")
    print()
    print("-" * (22 + 11 * len(sl_trail_ratios)))

    max_steps_shown = 40
    for step in range(1, max_steps_shown + 1):
        mfe_ticks = step * ratchet_step
        mfe_price = mfe_ticks * tick_size
        mfe_dollars = mfe_ticks * tick_value
        print(f"{step:>5} {mfe_price:>8.3f} {mfe_dollars:>9.2f}", end="")
        for ratio in sl_trail_ratios:
            locked_ticks = step * ratchet_step * ratio
            locked_dollars = locked_ticks * tick_value
            print(f" {locked_dollars:>10.2f}", end="")
        print()
        # Stop early if we're past all scenarios
        if mfe_ticks > max(move_scenarios_ticks) * 1.2:
            break

    # Table 2: Profit capture comparison at key price moves
    print(f"\n--- Profit Capture at Key Price Moves ---")
    header = f"{'Move':>12} {'MFE($/c)':>9} {'Ratchets':>9}"
    for ratio in sl_trail_ratios:
        for cap in max_ratchets_values:
            cap_str = "inf" if cap is None else str(cap)
            print(f" {'r='+str(ratio)+'/m='+cap_str:>14}", end="")
            header += f" {'r='+str(ratio)+'/m='+cap_str:>14}"
    print()

    # Actually print the header
    print(f"{'Move':>12} {'MFE($/c)':>9} {'Ratchets':>9}", end="")
    for ratio in sl_trail_ratios:
        for cap in max_ratchets_values:
            cap_str = "inf" if cap is None else str(cap)
            label = f"r={ratio}/m={cap_str}"
            print(f" {label:>14}", end="")
    print()
    print("-" * (30 + 15 * len(sl_trail_ratios) * len(max_ratchets_values)))

    for move_ticks in move_scenarios_ticks:
        move_price = move_ticks * tick_size
        move_dollars = move_ticks * tick_value
        raw_ratchets = math.floor(move_ticks / ratchet_step)

        label = f"${move_price:.2f}"
        print(f"{label:>12} {move_dollars:>9.2f} {raw_ratchets:>9}", end="")

        for ratio in sl_trail_ratios:
            for cap in max_ratchets_values:
                effective = min(raw_ratchets, cap) if cap is not None else raw_ratchets
                locked_ticks = effective * ratchet_step * ratio
                locked_dollars = locked_ticks * tick_value
                pct = (locked_dollars / move_dollars * 100) if move_dollars > 0 else 0
                print(f" ${locked_dollars:>6.2f}({pct:>3.0f}%)", end="")
        print()

    # Table 3: Max capture (where the cap kicks in)
    print(f"\n--- Maximum Capture (where cap kicks in) ---")
    for ratio in sl_trail_ratios:
        for cap in max_ratchets_values:
            if cap is None:
                print(f"  sl_trail_ratio={ratio}, max_ratchets=UNCAPPED: converges to {ratio*100:.0f}% of any move")
                continue
            cap_mfe_ticks = cap * ratchet_step
            cap_mfe_price = cap_mfe_ticks * tick_size
            cap_mfe_dollars = cap_mfe_ticks * tick_value
            locked_ticks = cap * ratchet_step * ratio
            locked_dollars = locked_ticks * tick_value
            print(
                f"  sl_trail_ratio={ratio}, max_ratchets={cap}: "
                f"caps at MFE=${cap_mfe_price:.2f} (${cap_mfe_dollars:.2f}/c), "
                f"locks ${locked_dollars:.2f}/c, "
                f"moves beyond this: capture % DROPS"
            )

    # Retracement analysis: how much can price pull back before stop hit?
    print(f"\n--- Retracement Room (price can pull back this much before stop) ---")
    print(f"{'Step':>5}", end="")
    for ratio in sl_trail_ratios:
        print(f" {'r='+str(ratio)+' room':>14}", end="")
    print()
    for step in [1, 2, 5, 10, 15, 20, 30]:
        mfe_ticks = step * ratchet_step
        mfe_price = mfe_ticks * tick_size
        print(f"{step:>5}", end="")
        for ratio in sl_trail_ratios:
            # Retracement room = MFE - SL level (as fraction of MFE)
            sl_ticks = step * ratchet_step * ratio
            room_ticks = mfe_ticks - sl_ticks
            room_pct = (room_ticks / mfe_ticks * 100) if mfe_ticks > 0 else 0
            room_price = room_ticks * tick_size
            print(f" ${room_price:>5.3f}({room_pct:>3.0f}%)", end="")
        print()


def breakeven_fee_analysis() -> None:
    """Analyze whether breakeven_buffer covers Coinbase FCM fees."""
    print(f"\n{'='*80}")
    print(" BREAKEVEN BUFFER vs FEES ANALYSIS")
    print(f"{'='*80}")
    # Coinbase FCM fee schedule (as of 2026):
    # Maker: 0.02%, Taker: 0.06% for metals futures (nano contracts)
    # But also per-contract minimums apply
    # Market orders (soft stop) are always taker
    print("""
  Coinbase FCM Fees (Nano Metals):
    Maker: 0.020%  |  Taker: 0.060%
    Per-contract minimum: ~$0.01 (negligible for metals)

  SLR (Nano Silver):
    breakeven_buffer = 10 ticks = 10 * $0.50 = $5.00/contract
    Typical entry price: ~$34.00/contract_notional
    Round-trip taker fee: 2 * 0.06% * $34.00 = $0.041 (negligible)
    Slippage estimate: 2-5 ticks = $1.00-$2.50/contract
    Total cost estimate: ~$1.00-$2.55
    Buffer surplus: $5.00 - $2.55 = $2.45 (SUFFICIENT)

  GOL (Nano Gold):
    breakeven_buffer = 30 ticks = 30 * $0.10 = $3.00/contract
    Typical entry price: ~$3,050.00/contract_notional
    Round-trip taker fee: 2 * 0.06% * $3050.00 = $3.66
    Slippage estimate: 10-20 ticks = $1.00-$2.00/contract
    Total cost estimate: ~$4.66-$5.66
    Buffer surplus: $3.00 - $5.66 = -$2.66 (INSUFFICIENT!)

    ** GOL breakeven_buffer=30 may NOT cover fees on a round-trip taker exit **
    ** Consider increasing to 60 ticks ($6.00) to safely cover fees **
""")


def initial_sl_analysis() -> None:
    """Compare initial SL distances for GOL at different tick counts."""
    print(f"\n{'='*80}")
    print(" INITIAL STOP-LOSS DISTANCE ANALYSIS")
    print(f"{'='*80}")
    print("""
  The initial SL must survive normal price noise (bid/ask wicks, microstructure)
  without being so wide that losses are unacceptable.

  Gold (GOL) at ~$4,570:
    - Nano contract: 1 troy oz, tick_size=$0.10, tick_value=$0.10/tick
    - Spread: typically $0.20-$0.50 (2-5 ticks)
    - Normal 1-min wicks: $5-$15 (50-150 ticks)
    - News/event wicks: $20-$40+ (200-400+ ticks)
""")
    print(f"  {'SL Ticks':>10} {'Distance':>10} {'Risk/ct':>10} {'Risk 3ct':>10} {'% of $4570':>12} {'Assessment':>20}")
    print(f"  {'-'*10} {'-'*10} {'-'*10} {'-'*10} {'-'*12} {'-'*20}")

    for ticks in [100, 150, 200, 250, 300]:
        dist = ticks * 0.10
        risk_1 = ticks * 0.10
        risk_3 = risk_1 * 3
        pct = dist / 4570 * 100
        if ticks == 100:
            note = "CURRENT -- wick bait"
        elif ticks == 150:
            note = "minimum viable"
        elif ticks == 200:
            note = "reasonable"
        elif ticks == 250:
            note = "comfortable"
        else:
            note = "wide / swing"
        print(f"  {ticks:>10} ${dist:>8.2f} ${risk_1:>8.2f} ${risk_3:>8.2f} {pct:>11.3f}% {note:>20}")

    print("""
  Silver (SLR) at ~$34.00:
    - Nano contract: 50 troy oz, tick_size=$0.005, tick_value=$0.25/tick
    - Normal 1-min wicks: $0.10-$0.30 (20-60 ticks)
""")
    print(f"  {'SL Ticks':>10} {'Distance':>10} {'Risk/ct':>10} {'Risk 2ct':>10} {'% of $34':>12} {'Assessment':>20}")
    print(f"  {'-'*10} {'-'*10} {'-'*10} {'-'*10} {'-'*12} {'-'*20}")

    for ticks in [80, 100, 120, 150, 200]:
        dist = ticks * 0.005
        risk_1 = ticks * 0.25
        risk_2 = risk_1 * 2
        pct = dist / 34.0 * 100
        if ticks == 100:
            note = "CURRENT"
        elif ticks == 80:
            note = "tight"
        elif ticks == 120:
            note = "comfortable"
        elif ticks == 150:
            note = "wide"
        else:
            note = "swing"
        print(f"  {ticks:>10} ${dist:>8.3f} ${risk_1:>8.2f} ${risk_2:>8.2f} {pct:>11.3f}% {note:>20}")


def main() -> None:
    initial_sl_analysis()

    # SLR: Nano Silver (current config values)
    model_instrument(
        name="SLR (Nano Silver)",
        tick_size=0.005,
        tick_value=0.25,
        ratchet_step=60,
        breakeven_threshold=40,
        breakeven_buffer=24,
        default_sl_ticks=100,
        sl_trail_ratios=[0.5, 0.6, 0.7],
        max_ratchets_values=[10, 30, 50, None],
        # Realistic SLR moves: $0.30 (1 step) to $3.00 (big trend)
        move_scenarios_ticks=[60, 120, 300, 600, 1000, 1500, 2000],
    )

    # GOL: Nano Gold (current config values)
    model_instrument(
        name="GOL (Nano Gold)",
        tick_size=0.10,
        tick_value=0.10,
        ratchet_step=30,
        breakeven_threshold=80,
        breakeven_buffer=60,
        default_sl_ticks=200,
        sl_trail_ratios=[0.5, 0.6, 0.7],
        max_ratchets_values=[15, 30, 50, None],
        # Realistic GOL moves: $3.00 (1 step) to $50.00 (big trend)
        move_scenarios_ticks=[30, 60, 150, 300, 500, 800, 1200],
    )

    breakeven_fee_analysis()

    # Recommendation summary
    print(f"\n{'='*80}")
    print(" RECOMMENDATIONS")
    print(f"{'='*80}")
    print("""
  The key tradeoff: higher sl_trail_ratio locks more profit per step but
  gives less retracement room. In trend-following, you want to stay in the
  trade through normal pullbacks while capturing most of the trend.

  With ratchet exits (not continuous trailing), the stop only tightens at
  discrete steps. Between steps, the price has the full (1 - sl_trail_ratio)
  * ratchet_step_size of room before hitting the stop.

  At step N with ratio R:
    Retracement room = N * step * (1-R) * tick_size
    This GROWS with N -- deeper into a trend, you have MORE room

  At step 1 (the vulnerable step):
    ratio=0.5: room = 30 ticks (SLR=$0.15, GOL=$3.00)
    ratio=0.6: room = 24 ticks (SLR=$0.12, GOL=$2.40)
    ratio=0.7: room = 18 ticks (SLR=$0.09, GOL=$1.80)
""")


if __name__ == "__main__":
    main()
