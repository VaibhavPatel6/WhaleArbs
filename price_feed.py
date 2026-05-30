"""
Real-time crypto price feed via Coinbase public APIs (no API key required).
  - Spot prices  : api.coinbase.com/v2/prices/{pair}/spot
  - 15-min OHLC  : api.exchange.coinbase.com/products/{pair}/candles?granularity=900
"""

import math
import time
import logging
import httpx

logger = logging.getLogger(__name__)

COINBASE_V2   = "https://api.coinbase.com/v2"
COINBASE_EXCH = "https://api.exchange.coinbase.com"

PAIRS = {
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
}

PERIODS_PER_YEAR = 35_040   # 15-min periods in 365 days


class PriceFeed:
    def __init__(self):
        self.client = httpx.Client(timeout=8.0)
        self._vol_cache: dict[str, tuple[float, float]] = {}

    def get_price(self, asset: str) -> float:
        pair = PAIRS[asset.upper()]
        # Use Exchange ticker (real-time last trade) rather than v2 spot (can lag)
        resp = self.client.get(f"{COINBASE_EXCH}/products/{pair}/ticker")
        resp.raise_for_status()
        return float(resp.json()["price"])

    def get_prices(self) -> dict[str, float]:
        return {asset: self.get_price(asset) for asset in PAIRS}

    def get_annualized_vol(self, asset: str, lookback_periods: int = 96) -> float:
        """
        Annualized vol from recent 15-min candles (lookback_periods=96 → last 24h).
        Result is cached for 15 minutes.
        """
        cached = self._vol_cache.get(asset)
        if cached:
            vol, ts = cached
            if time.time() - ts < 900:
                return vol

        try:
            pair = PAIRS[asset.upper()]
            resp = self.client.get(
                f"{COINBASE_EXCH}/products/{pair}/candles",
                params={"granularity": 900},   # 900 seconds = 15 min
            )
            resp.raise_for_status()
            # Format: [[time, low, high, open, close, volume], ...]  newest first
            candles = resp.json()
            closes = [float(c[4]) for c in candles if len(c) >= 5]

            if len(closes) < 5:
                return self._fallback_vol(asset)

            returns = [math.log(closes[i] / closes[i + 1]) for i in range(len(closes) - 1)]
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / max(len(returns) - 1, 1)
            vol = math.sqrt(variance) * math.sqrt(PERIODS_PER_YEAR)

            self._vol_cache[asset] = (vol, time.time())
            logger.info(f"{asset} annualized vol (15-min): {vol:.1%}")
            return vol

        except Exception as e:
            logger.warning(f"Vol fetch failed for {asset}: {e} — using fallback")
            return self._fallback_vol(asset)

    def get_recent_drift(self, asset: str, lookback_candles: int = 8) -> float:
        """
        Estimate short-term annualized drift from the last `lookback_candles` 15-min candles.
        lookback_candles=8 covers the last 2 hours.
        Result is capped at ±200% annual to prevent extreme extrapolation.
        """
        try:
            pair = PAIRS[asset.upper()]
            resp = self.client.get(
                f"{COINBASE_EXCH}/products/{pair}/candles",
                params={"granularity": 900},
            )
            resp.raise_for_status()
            candles = resp.json()
            closes = [float(c[4]) for c in candles[:lookback_candles + 1]]

            if len(closes) < 2:
                return 0.0

            returns = [math.log(closes[i] / closes[i + 1]) for i in range(len(closes) - 1)]
            mean_return_per_period = sum(returns) / len(returns)
            annualized = mean_return_per_period * PERIODS_PER_YEAR
            return max(-2.0, min(2.0, annualized))   # cap at ±200%

        except Exception as e:
            logger.debug(f"Drift fetch failed for {asset}: {e}")
            return 0.0

    @staticmethod
    def _fallback_vol(asset: str) -> float:
        return {"BTC": 0.75, "ETH": 0.90}.get(asset.upper(), 0.80)
