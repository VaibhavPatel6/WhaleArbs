"""
Arbitrage Detection Engine
===========================
Scans Kalshi and Polymarket for the same event and detects
cross-platform arbitrage opportunities.

Arbitrage logic:
  For event E with binary outcomes YES / NO:
    - Platform A: best_yes_ask_A, best_no_ask_A
    - Platform B: best_yes_ask_B, best_no_ask_B

  Arb Type 1: Buy YES on A + Buy NO on B
    profit = 1.0 - (best_yes_ask_A + best_no_ask_B)

  Arb Type 2: Buy YES on B + Buy NO on A
    profit = 1.0 - (best_yes_ask_B + best_no_ask_A)

  If profit > min_profit_threshold (e.g., 0.02 = 2%), flag as opportunity.

Market Matching:
  We match markets using normalized question text similarity.
  Kalshi titles and Polymarket questions are tokenized and compared
  with a fuzzy match score. Markets above a similarity threshold are paired.
"""

import re
import time
import logging
from dataclasses import dataclass, field
from typing import Optional
from difflib import SequenceMatcher
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

MIN_PROFIT_THRESHOLD = 0.015   # 1.5% minimum profit after fees
SIMILARITY_THRESHOLD = 0.57    # fuzzy match score for market pairing
KALSHI_FEE = 0.007             # ~0.7% taker fee
POLYMARKET_FEE = 0.02          # ~2% taker fee (varies)
TOTAL_FEE_ESTIMATE = KALSHI_FEE + POLYMARKET_FEE
MIN_PRICE = 0.02               # ignore any leg priced below 2¢ (illiquid/stale)


# ─── Data Models ────────────────────────────────────────────────────────────────

@dataclass
class MarketSnapshot:
    """Normalized market data from either platform."""
    platform: str           # "kalshi" or "polymarket"
    market_id: str          # ticker (Kalshi) or condition_id (Polymarket)
    title: str              # human-readable question
    yes_ask: Optional[float]  # best ask price for YES (0.0–1.0)
    no_ask: Optional[float]   # best ask price for NO (0.0–1.0)
    yes_bid: Optional[float]
    no_bid: Optional[float]
    url: str                # direct link to the market
    volume_24h: float = 0.0
    close_time: Optional[str] = None
    normalized_title: str = field(default="", init=False)

    def __post_init__(self):
        self.normalized_title = normalize_title(self.title)


@dataclass
class ArbitrageOpportunity:
    """A detected cross-platform arbitrage opportunity."""
    id: str
    market_a: MarketSnapshot
    market_b: MarketSnapshot
    arb_type: str           # "buy_yes_A_no_B" or "buy_yes_B_no_A"
    yes_platform: str       # platform to buy YES on
    no_platform: str        # platform to buy NO on
    yes_market_id: str
    no_market_id: str
    yes_ask: float          # price to buy YES
    no_ask: float           # price to buy NO
    gross_profit_pct: float
    net_profit_pct: float   # after estimated fees
    similarity_score: float
    detected_at: float = field(default_factory=time.time)
    title: str = ""

    @property
    def total_cost(self) -> float:
        return self.yes_ask + self.no_ask

    @property
    def detected_at_iso(self) -> str:
        return datetime.fromtimestamp(self.detected_at, tz=timezone.utc).isoformat()

    def yes_url(self) -> str:
        m = self.market_a if self.yes_platform == self.market_a.platform else self.market_b
        return m.url

    def no_url(self) -> str:
        m = self.market_a if self.no_platform == self.market_a.platform else self.market_b
        return m.url

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title or self.market_a.title,
            "yes_platform": self.yes_platform,
            "no_platform": self.no_platform,
            "yes_market_id": self.yes_market_id,
            "no_market_id": self.no_market_id,
            "yes_ask": round(self.yes_ask, 4),
            "no_ask": round(self.no_ask, 4),
            "total_cost": round(self.total_cost, 4),
            "gross_profit_pct": round(self.gross_profit_pct * 100, 2),
            "net_profit_pct": round(self.net_profit_pct * 100, 2),
            "similarity_score": round(self.similarity_score, 2),
            "detected_at": self.detected_at_iso,
            "yes_url": self.yes_url(),
            "no_url": self.no_url(),
            "market_a_title": self.market_a.title,
            "market_b_title": self.market_b.title,
        }


# ─── Title Normalization & Matching ─────────────────────────────────────────────

STOP_WORDS = {
    "will", "the", "a", "an", "be", "is", "are", "was", "were", "in", "on",
    "at", "to", "of", "by", "for", "or", "and", "that", "this", "it", "its",
    "who", "what", "when", "where", "which", "if", "would", "could", "should",
    "win", "wins", "lose", "loses", "by", "before", "after", "than", "more",
    "presidential", "election", "candidate", "market",
}

def normalize_title(title: str) -> str:
    """Lowercase, remove punctuation, strip stop words, sort tokens."""
    t = title.lower()
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    tokens = [w for w in t.split() if w not in STOP_WORDS and len(w) > 2]
    return " ".join(sorted(set(tokens)))  # sorted for order-insensitive comparison


def title_similarity(a: str, b: str) -> float:
    """Fuzzy similarity between two normalized titles (0.0–1.0)."""
    return SequenceMatcher(None, a, b).ratio()


def find_matching_markets(
    kalshi_markets: list[MarketSnapshot],
    poly_markets: list[MarketSnapshot],
    threshold: float = SIMILARITY_THRESHOLD,
) -> list[tuple[MarketSnapshot, MarketSnapshot, float]]:
    """
    Return pairs of (kalshi_market, poly_market, similarity_score)
    for markets that appear to cover the same event.
    """
    pairs = []
    for km in kalshi_markets:
        best_match = None
        best_score = 0.0
        for pm in poly_markets:
            score = title_similarity(km.normalized_title, pm.normalized_title)
            if score > best_score:
                best_score = score
                best_match = pm
        if best_match and best_score >= threshold:
            pairs.append((km, best_match, best_score))
            logger.debug(f"Matched [{best_score:.2f}]: '{km.title}' <-> '{best_match.title}'")
    return pairs


# ─── Arbitrage Detection ─────────────────────────────────────────────────────────

def detect_arbitrage(
    market_a: MarketSnapshot,
    market_b: MarketSnapshot,
    similarity: float,
    min_profit: float = MIN_PROFIT_THRESHOLD,
) -> Optional[ArbitrageOpportunity]:
    """
    Check two matched markets for arbitrage.
    Returns an ArbitrageOpportunity if one exists, else None.
    """
    # Both directions
    opportunities = []

    # Type 1: YES on A, NO on B
    if (market_a.yes_ask is not None and market_b.no_ask is not None
            and market_a.yes_ask >= MIN_PRICE and market_b.no_ask >= MIN_PRICE):
        gross = 1.0 - (market_a.yes_ask + market_b.no_ask)
        net = gross - TOTAL_FEE_ESTIMATE
        if net > min_profit:
            opp = ArbitrageOpportunity(
                id=f"{market_a.market_id}__{market_b.market_id}__1",
                market_a=market_a,
                market_b=market_b,
                arb_type="buy_yes_A_no_B",
                yes_platform=market_a.platform,
                no_platform=market_b.platform,
                yes_market_id=market_a.market_id,
                no_market_id=market_b.market_id,
                yes_ask=market_a.yes_ask,
                no_ask=market_b.no_ask,
                gross_profit_pct=gross,
                net_profit_pct=net,
                similarity_score=similarity,
                title=market_a.title,
            )
            opportunities.append(opp)

    # Type 2: YES on B, NO on A
    if (market_b.yes_ask is not None and market_a.no_ask is not None
            and market_b.yes_ask >= MIN_PRICE and market_a.no_ask >= MIN_PRICE):
        gross = 1.0 - (market_b.yes_ask + market_a.no_ask)
        net = gross - TOTAL_FEE_ESTIMATE
        if net > min_profit:
            opp = ArbitrageOpportunity(
                id=f"{market_b.market_id}__{market_a.market_id}__2",
                market_a=market_a,
                market_b=market_b,
                arb_type="buy_yes_B_no_A",
                yes_platform=market_b.platform,
                no_platform=market_a.platform,
                yes_market_id=market_b.market_id,
                no_market_id=market_a.market_id,
                yes_ask=market_b.yes_ask,
                no_ask=market_a.no_ask,
                gross_profit_pct=gross,
                net_profit_pct=net,
                similarity_score=similarity,
                title=market_b.title,
            )
            opportunities.append(opp)

    if not opportunities:
        return None

    # Return the best opportunity (highest net profit)
    return max(opportunities, key=lambda o: o.net_profit_pct)


# ─── Full Scan ───────────────────────────────────────────────────────────────────

def scan_for_arbitrage(
    kalshi_markets: list[MarketSnapshot],
    poly_markets: list[MarketSnapshot],
    min_profit: float = MIN_PROFIT_THRESHOLD,
) -> list[ArbitrageOpportunity]:
    """
    Full arbitrage scan across all matched market pairs.
    Returns sorted list of opportunities (best profit first).
    """
    pairs = find_matching_markets(kalshi_markets, poly_markets)
    logger.info(f"Found {len(pairs)} matched market pairs across {len(kalshi_markets)} Kalshi + {len(poly_markets)} Poly markets")

    opportunities = []
    for km, pm, sim in pairs:
        opp = detect_arbitrage(km, pm, sim, min_profit)
        if opp:
            logger.info(
                f"ARB FOUND: {opp.net_profit_pct*100:.2f}% net | "
                f"'{km.title}' | YES@{opp.yes_platform} NO@{opp.no_platform}"
            )
            opportunities.append(opp)

    return sorted(opportunities, key=lambda o: o.net_profit_pct, reverse=True)
