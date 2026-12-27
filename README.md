# Arunika Perps Quality

[![make.fun](https://img.shields.io/badge/make.fun-predicted--perps--week--01-blue)](https://make.fun/c/predicted-perps-week-01)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![paper](https://img.shields.io/badge/predicted.gg-paper%20trading-orange)](https://predicted.gg)

Live crypto-perpetuals paper-trading bot for the make.fun
[predicted-perps-week-01](https://make.fun/c/predicted-perps-week-01)
race on [predicted.gg](https://predicted.gg): seven days around the
clock (26 Dec 2026 23:48 UTC to 2 Jan 2027 23:48 UTC), scored by
MPPM(gamma=10) over eight UTC calendar-day splits.

Strategy: hourly momentum rotation across liquid USD perpetuals
(BTC, ETH, SOL, LINK, XRP, DOGE on Hyperliquid), one position at a
time, long or short, sized 12–20% of equity by signal strength and
capped at 24% (the venue rejects orders above 25%). A -0.30% daily
stop, a +0.25% daily profit lock, no new positions in the final
hours, and a flat book well before the deadline — consistency across
the daily splits is what MPPM(gamma=10) rewards, and notional stays
small enough that liquidation is not a realistic outcome.

`bot.py` runs live on the entrant's machine; `main.py` is the offline
sandbox entrypoint that copies the `PREDICTED.json` bind receipt to
`/output`. Paper trading only; no real money, no secrets in this repo.
