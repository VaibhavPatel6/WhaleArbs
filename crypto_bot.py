"""
Kalshi Crypto 15-min Trading Bot
==================================
Exploits mispricings between Kalshi's binary crypto markets and a
fair-value log-normal model driven by real-time Binance prices.

Strategy:
  1. Scan Kalshi for BTC/ETH markets closing in the next 2–15 minutes
  2. Fetch spot price from Binance
  3. Compute fair P(above/below threshold) with a log-normal model
  4. If the Kalshi ask price has edge > EDGE_THRESHOLD, place a limit order
  5. Repeat every SCAN_INTERVAL seconds

Risk controls:
  - DRY_RUN=true by default (paper trading — no real orders)
  - MAX_POSITION_USD caps dollars risked per trade
  - MAX_OPEN_POSITIONS caps concurrent open bets
  - Skip illiquid markets (< MIN_VOLUME_CONTRACTS daily)
  - Skip markets with < MIN_MINUTES_TO_RESOLVE remaining

Run:
  python crypto_bot.py                  # uses env file for config
  DRY_RUN=false python crypto_bot.py    # live trading (careful!)
"""

import math
import time
import re
import os
import logging
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional
from pathlib import Path

from dotenv import load_dotenv

from kalshi_client import KalshiClient
from price_feed import PriceFeed

load_dotenv("env")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("crypto_bot")

# ─── Config ──────────────────────────────────────────────────────────────────────

EDGE_THRESHOLD = float(os.getenv("CRYPTO_EDGE_THRESHOLD", "0.10"))   # 10% min edge vs market ask
MIN_VOLUME_CONTRACTS = int(os.getenv("CRYPTO_MIN_VOLUME", "0"))       # volume filter (0 = off)
MAX_POSITION_USD = float(os.getenv("MAX_POSITION_USD", "50"))         # $ per trade leg (conservative)
MAX_CONTRACTS_PER_TRADE = 200                                          # hard cap per order
MAX_OPEN_POSITIONS = int(os.getenv("CRYPTO_MAX_POSITIONS", "5"))
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL_SECONDS", "60"))
MIN_MINUTES_TO_RESOLVE = 60.0   # need time for orders to be placed and (maybe) filled
MAX_MINUTES_TO_RESOLVE = 1500.0 # up to ~25 hours out
MAX_THRESHOLD_PCT_FROM_SPOT = 0.04  # only trade markets within 4% of current price
KALSHI_FEE = 0.007              # ~0.7% taker fee per leg

CRYPTO_SERIES_PREFIXES = {
    "BTC": "KXBTC",
    "ETH": "KXETH",
}

HISTORY_FILE = Path("crypto_bot_history.json")


# ─── Data Models ─────────────────────────────────────────────────────────────────

@dataclass
class CryptoMarketInfo:
    ticker: str
    asset: str            # "BTC" or "ETH"
    threshold: float      # USD price the market resolves against
    above: bool           # True = YES wins if price > threshold
    close_time: datetime
    minutes_to_resolve: float
    yes_ask: Optional[float]
    no_ask: Optional[float]
    yes_bid: Optional[float]
    no_bid: Optional[float]
    volume: float         # daily volume in contracts


@dataclass
class TradeSignal:
    market: CryptoMarketInfo
    side: str             # "yes" or "no"
    fair_prob: float      # our model's probability that YES resolves
    kalshi_price: float   # price we'd pay (decimal, 0–1)
    edge: float           # expected edge after fees
    contracts: int
    expected_profit: float  # dollars if edge holds


# ─── Math helpers ─────────────────────────────────────────────────────────────────

def norm_cdf(x: float) -> float:
    """Standard normal CDF — uses math.erfc, no external deps."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


def fair_prob_above(
    current: float,
    threshold: float,
    minutes: float,
    annual_vol: float,
    annual_drift: float = 0.0,
) -> float:
    """
    Log-normal P(price > threshold after `minutes` minutes).
    Uses Black-Scholes d2 with optional drift (GBM with drift μ, vol σ):
      P(S_T > K) = N( [ln(S/K) + (μ - σ²/2)*T] / (σ*√T) )
    """
    T = minutes / (365 * 24 * 60)
    if T <= 0:
        return 1.0 if current > threshold else 0.0
    d = (math.log(current / threshold) + (annual_drift - annual_vol ** 2 / 2) * T) / (
        annual_vol * math.sqrt(T)
    )
    return norm_cdf(d)


# ─── Market parsing ───────────────────────────────────────────────────────────────

def _parse_threshold_from_title(title: str) -> Optional[tuple[bool, float]]:
    """
    Extract (above, threshold) from a Kalshi market title like:
      "Will Bitcoin (BTC) be above $96,000 at 3:15 PM ET on May 23, 2025?"
    Returns None if pattern not found.
    """
    m = re.search(r"\b(above|below)\s+\$([0-9,]+(?:\.[0-9]+)?)", title, re.IGNORECASE)
    if not m:
        return None
    above = m.group(1).lower() == "above"
    threshold = float(m.group(2).replace(",", ""))
    return above, threshold


def _parse_threshold_from_ticker(ticker: str) -> Optional[tuple[bool, float]]:
    """
    Extract (above, threshold) from ticker suffix like -B96000 or -T96000.
    Kalshi convention: B = above (buy YES), T = tail (below).
    Also handles -A (above) and -BL (below) seen in some series.
    """
    m = re.search(r"-([A-Z]+)(\d+)$", ticker)
    if not m:
        return None
    flag = m.group(1).upper()
    threshold = float(m.group(2))
    above = flag in ("B", "A")  # B/A = above, T/BL = below
    return above, threshold


def parse_close_time(market: dict) -> Optional[datetime]:
    for key in ("close_time", "expiration_time", "expiration_ts"):
        val = market.get(key)
        if not val:
            continue
        if isinstance(val, (int, float)):
            return datetime.fromtimestamp(val, tz=timezone.utc)
        if isinstance(val, str):
            try:
                return datetime.fromisoformat(val.replace("Z", "+00:00"))
            except ValueError:
                continue
    return None


# ─── Bot ─────────────────────────────────────────────────────────────────────────

class KalshiCryptoBot:
    def __init__(self, kalshi: KalshiClient, feed: PriceFeed, dry_run: bool = True):
        self.kalshi = kalshi
        self.feed = feed
        self.dry_run = dry_run
        self.open_positions: list[dict] = []
        self.trade_log: list[dict] = []
        self._load_history()

    # ── Persistence ──────────────────────────────────────────────────────────────

    def _load_history(self):
        if HISTORY_FILE.exists():
            try:
                self.trade_log = json.loads(HISTORY_FILE.read_text())
                logger.info(f"Loaded {len(self.trade_log)} historical trades")
            except Exception:
                self.trade_log = []

    def _save_history(self):
        try:
            HISTORY_FILE.write_text(json.dumps(self.trade_log, indent=2))
        except Exception as e:
            logger.warning(f"Could not save history: {e}")

    # ── Market discovery ─────────────────────────────────────────────────────────

    def fetch_crypto_markets(self) -> list[dict]:
        """Fetch open Kalshi crypto markets (BTC + ETH) via series-filtered API."""
        markets = []
        for asset, prefix in CRYPTO_SERIES_PREFIXES.items():
            data = self.kalshi._get("/markets", params={"series_ticker": prefix, "status": "open", "limit": 200})
            markets.extend(data.get("markets", []))
        return markets

    def parse_market(self, raw: dict, spot: float) -> Optional[CryptoMarketInfo]:
        """Parse a raw Kalshi market dict. Returns None if unrecognized, out of time window, or too far OTM."""
        ticker = raw.get("ticker", "")
        title = raw.get("title", "")

        asset = next(
            (a for a, prefix in CRYPTO_SERIES_PREFIXES.items() if ticker.startswith(prefix)),
            None,
        )
        if not asset:
            return None

        close_time = parse_close_time(raw)
        if not close_time:
            return None
        now = datetime.now(timezone.utc)
        minutes_left = (close_time - now).total_seconds() / 60
        if minutes_left < MIN_MINUTES_TO_RESOLVE or minutes_left > MAX_MINUTES_TO_RESOLVE:
            return None

        parsed = _parse_threshold_from_title(title) or _parse_threshold_from_ticker(ticker)
        if not parsed:
            logger.debug(f"Cannot parse threshold from {ticker}: {title!r}")
            return None
        above, threshold = parsed

        # Only trade near-the-money markets — skip deep OTM (not enough edge opportunity)
        pct_from_spot = abs(threshold - spot) / spot
        if pct_from_spot > MAX_THRESHOLD_PCT_FROM_SPOT:
            return None

        try:
            prices = self.kalshi.get_best_prices(ticker)
        except Exception as e:
            logger.debug(f"Orderbook failed for {ticker}: {e}")
            return None

        volume = float(raw.get("volume", 0) or 0)

        return CryptoMarketInfo(
            ticker=ticker,
            asset=asset,
            threshold=threshold,
            above=above,
            close_time=close_time,
            minutes_to_resolve=minutes_left,
            yes_ask=prices.get("yes_ask"),
            no_ask=prices.get("no_ask"),
            yes_bid=prices.get("yes_bid"),
            no_bid=prices.get("no_bid"),
            volume=volume,
        )

    # ── Signal generation ────────────────────────────────────────────────────────

    def compute_signals(self, prices: dict[str, float]) -> list[TradeSignal]:
        raw_markets = self.fetch_crypto_markets()
        logger.info(f"Fetched {len(raw_markets)} crypto markets from Kalshi")

        signals: list[TradeSignal] = []

        for raw in raw_markets:
            ticker = raw.get("ticker", "")
            asset = next((a for a, p in CRYPTO_SERIES_PREFIXES.items() if ticker.startswith(p)), None)
            if not asset:
                continue
            spot = prices.get(asset)
            if not spot:
                continue

            info = self.parse_market(raw, spot)
            if not info:
                continue
            if info.volume < MIN_VOLUME_CONTRACTS:
                continue

            # Require a two-sided market (both bid and ask on YES side)
            if info.yes_bid is None or info.yes_ask is None:
                continue
            if info.no_bid is None or info.no_ask is None:
                continue

            annual_vol   = self.feed.get_annualized_vol(info.asset)
            annual_drift = self.feed.get_recent_drift(info.asset)
            logger.debug(f"{info.asset} drift={annual_drift:.0%}/yr vol={annual_vol:.0%}/yr")

            # Fair probability YES wins (log-normal with drift)
            p_yes = fair_prob_above(spot, info.threshold, info.minutes_to_resolve, annual_vol, annual_drift)
            if not info.above:
                p_yes = 1.0 - p_yes

            # Market mid-price for YES
            yes_mid = (info.yes_bid + info.yes_ask) / 2

            # Sanity check: model and market mid should agree within 35%
            # Large divergences indicate parsing issues or non-standard market structure
            if abs(p_yes - yes_mid) > 0.35:
                logger.debug(
                    f"Skipping {info.ticker}: model={p_yes:.0%} vs market_mid={yes_mid:.0%} — "
                    f"divergence too large, likely non-standard market"
                )
                continue

            # YES leg: we pay the ask, edge vs fair value
            if 0.02 < info.yes_ask < 0.98:
                yes_edge = p_yes - info.yes_ask - KALSHI_FEE
                if yes_edge >= EDGE_THRESHOLD:
                    contracts = min(int(MAX_POSITION_USD / info.yes_ask), MAX_CONTRACTS_PER_TRADE)
                    contracts = max(1, contracts)
                    signals.append(TradeSignal(
                        market=info,
                        side="yes",
                        fair_prob=p_yes,
                        kalshi_price=info.yes_ask,
                        edge=yes_edge,
                        contracts=contracts,
                        expected_profit=contracts * yes_edge,
                    ))

            # NO leg
            if 0.02 < info.no_ask < 0.98:
                no_edge = (1.0 - p_yes) - info.no_ask - KALSHI_FEE
                if no_edge >= EDGE_THRESHOLD:
                    contracts = min(int(MAX_POSITION_USD / info.no_ask), MAX_CONTRACTS_PER_TRADE)
                    contracts = max(1, contracts)
                    signals.append(TradeSignal(
                        market=info,
                        side="no",
                        fair_prob=p_yes,
                        kalshi_price=info.no_ask,
                        edge=no_edge,
                        contracts=contracts,
                        expected_profit=contracts * no_edge,
                    ))

        signals.sort(key=lambda s: s.edge, reverse=True)
        return signals

    # ── Order execution ──────────────────────────────────────────────────────────

    def execute(self, signal: TradeSignal) -> bool:
        tag = "[DRY RUN] " if self.dry_run else ""
        logger.info(
            f"{tag}BUY {signal.contracts}x {signal.market.ticker} {signal.side.upper()} "
            f"@ {signal.kalshi_price:.2%} | fair={signal.fair_prob:.2%} | "
            f"edge={signal.edge:.2%} | {signal.market.minutes_to_resolve:.1f}min left | "
            f"exp_profit=${signal.expected_profit:.2f}"
        )

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "ticker": signal.market.ticker,
            "asset": signal.market.asset,
            "threshold": signal.market.threshold,
            "above": signal.market.above,
            "side": signal.side,
            "contracts": signal.contracts,
            "price": signal.kalshi_price,
            "fair_prob": round(signal.fair_prob, 4),
            "edge": round(signal.edge, 4),
            "minutes_to_resolve": round(signal.market.minutes_to_resolve, 2),
            "dry_run": self.dry_run,
            "order_id": None,
        }

        if not self.dry_run:
            try:
                price_cents = round(signal.kalshi_price * 100)
                kwargs = dict(
                    ticker=signal.market.ticker,
                    side=signal.side,
                    action="buy",
                    count=signal.contracts,
                    order_type="limit",
                )
                if signal.side == "yes":
                    kwargs["yes_price"] = price_cents
                else:
                    kwargs["no_price"] = price_cents

                resp = self.kalshi.place_order(**kwargs)
                order_id = resp.get("order", {}).get("order_id")
                record["order_id"] = order_id
                logger.info(f"Order placed: {order_id}")
            except Exception as e:
                logger.error(f"Order failed for {signal.market.ticker}: {e}")
                return False

        self.trade_log.append(record)
        self._save_history()
        return True

    # ── Main loop ────────────────────────────────────────────────────────────────

    def scan_once(self):
        logger.info("─" * 60)

        try:
            prices = self.feed.get_prices()
        except Exception as e:
            logger.error(f"Price feed error: {e}")
            return

        price_str = " | ".join(f"{a}: ${p:,.2f}" for a, p in prices.items())
        logger.info(f"Spot prices — {price_str}")

        try:
            signals = self.compute_signals(prices)
        except Exception as e:
            logger.error(f"Signal scan error: {e}", exc_info=True)
            return

        if not signals:
            logger.info("No signals above edge threshold — waiting")
            return

        logger.info(f"{len(signals)} signal(s) found:")
        for s in signals[:10]:
            direction = "above" if s.market.above else "below"
            logger.info(
                f"  {s.market.ticker} | {s.side.upper()} @ {s.kalshi_price:.2%} | "
                f"fair={s.fair_prob:.2%} | edge={s.edge:.2%} | "
                f"${s.market.threshold:,.0f} {direction} | {s.market.minutes_to_resolve:.1f}min"
            )

        open_count = len(self.open_positions)
        for signal in signals:
            if open_count >= MAX_OPEN_POSITIONS:
                logger.info(f"Max positions ({MAX_OPEN_POSITIONS}) reached — skipping remaining signals")
                break
            if self.execute(signal):
                self.open_positions.append({"ticker": signal.market.ticker, "side": signal.side})
                open_count += 1

    def print_summary(self):
        total = len(self.trade_log)
        live = [t for t in self.trade_log if not t.get("dry_run")]
        dry = [t for t in self.trade_log if t.get("dry_run")]
        logger.info(f"Session summary — {total} total trades ({len(live)} live, {len(dry)} dry-run)")

    def run(self):
        mode = "DRY RUN (paper trading)" if self.dry_run else "LIVE TRADING"
        logger.info("=" * 60)
        logger.info(f"Kalshi Crypto Bot — {mode}")
        logger.info(f"  Assets      : {', '.join(CRYPTO_SERIES_PREFIXES.keys())}")
        logger.info(f"  Edge thresh : {EDGE_THRESHOLD:.1%}")
        logger.info(f"  Max position: ${MAX_POSITION_USD:.0f} per trade")
        logger.info(f"  Max positions: {MAX_OPEN_POSITIONS}")
        logger.info(f"  Scan interval: {SCAN_INTERVAL}s")
        logger.info(f"  Window      : {MIN_MINUTES_TO_RESOLVE}–{MAX_MINUTES_TO_RESOLVE} min to resolve")
        logger.info("=" * 60)

        try:
            while True:
                try:
                    self.scan_once()
                except Exception as e:
                    logger.error(f"Unexpected scan error: {e}", exc_info=True)

                logger.info(f"Next scan in {SCAN_INTERVAL}s  (Ctrl+C to stop)")
                time.sleep(SCAN_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Bot stopped")
        finally:
            self.print_summary()


# ─── Entry point ─────────────────────────────────────────────────────────────────

def main():
    dry_run = os.getenv("DRY_RUN", "true").lower() != "false"

    api_key_id = os.getenv("KALSHI_API_KEY_ID")
    private_key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH")
    demo = os.getenv("DEMO_MODE", "false").lower() == "true"

    if not api_key_id or not private_key_path:
        raise SystemExit(
            "Missing KALSHI_API_KEY_ID or KALSHI_PRIVATE_KEY_PATH in env file"
        )

    kalshi = KalshiClient(
        api_key_id=api_key_id,
        private_key_path=private_key_path,
        demo=demo,
    )
    feed = PriceFeed()

    bot = KalshiCryptoBot(kalshi=kalshi, feed=feed, dry_run=dry_run)
    bot.run()


if __name__ == "__main__":
    main()
