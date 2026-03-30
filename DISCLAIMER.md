# Disclaimer

## Risk Warning

**Trading options, futures, and other financial derivatives involves significant risk of financial loss.** You can lose some or all of your invested capital. Only trade with money you can afford to lose.

## Software Status

GUARDIAN is in **active development (beta)**. While the system has been tested in sandbox and live environments, it may contain bugs, unexpected behaviors, or edge cases that have not yet been discovered. The software is provided on an "as is" basis.

## Not Financial Advice

This software is **not financial advice** and does not constitute a recommendation to trade any financial instrument. GUARDIAN is a tool for automating trade exit management -- it does not generate trade ideas, provide market analysis, or make entry decisions.

The authors and contributors are not registered financial advisors, broker-dealers, or investment professionals.

## User Responsibility

By using this software, **you assume ALL responsibility** for any trades executed, modified, or managed by GUARDIAN. This includes but is not limited to:

- Orders placed on your brokerage account
- Stop-loss and profit-target levels selected by the exit profiles
- Trailing stop activations and ratchet adjustments
- End-of-day position flattening
- Any financial losses resulting from system operation, malfunction, or misconfiguration

## Exit Profile Parameters

The exit profiles included in this repository (profit targets, stop losses, trailing stop parameters) were derived from **one trader's historical data** and MFE/MAE analysis. These parameters reflect a specific trading style, strategy, and market regime. They may not be appropriate for your strategy, risk tolerance, account size, or market conditions.

You are strongly encouraged to review and adjust all exit parameters before deploying with real capital.

## No Warranty

This software is distributed under the GNU Affero General Public License v3.0, which explicitly states:

> THERE IS NO WARRANTY FOR THE PROGRAM, TO THE EXTENT PERMITTED BY APPLICABLE LAW. THE PROGRAM IS PROVIDED "AS IS" WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESSED OR IMPLIED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE.

See the [LICENSE](LICENSE) file for the complete terms.

## Recommendations

- **Always test with sandbox or paper trading first.** Both Tradier and Coinbase offer sandbox environments. Use them extensively before connecting to a live account.
- **Start with small position sizes.** When transitioning to live trading, begin with the minimum position size your strategy allows. Scale up only after verifying correct behavior over multiple trading sessions.
- **Monitor the system actively.** Do not deploy GUARDIAN and walk away, especially during initial live use. Watch the logs, verify orders, and confirm exit behavior matches your expectations.
- **Past performance does not guarantee future results.** Historical MFE/MAE analysis provides a starting point for exit parameters, but market conditions change. Parameters that worked in one regime may fail in another.
