"""
Polymarket CLOB API Client
Docs: https://docs.polymarket.com/
CLOB: https://clob.polymarket.com

Polymarket uses a Central Limit Order Book (CLOB) on Polygon.
Each market has two ERC-1155 tokens: YES (outcome A) and NO (outcome B).
Prices are in USDC (0.0 – 1.0).

Authentication: Sign orders with an Ethereum private key (EOA) or via Polymarket's
proxy wallet system. For just reading data, no auth is needed.
"""

import time
import json
import logging
from typing import Optional
from datetime import datetime

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct

logger = logging.getLogger(__name__)

CLOB_URL = "https://clob.polymarket.com"
GAMMA_URL = "https://gamma-api.polymarket.com"  # Market metadata


class PolymarketClient:
    """
    Polymarket CLOB API client.

    For read-only (scanning arbs): no credentials needed.
    For order execution: provide private_key (Ethereum EOA).

    To fund: deposit USDC to your wallet on Polygon, then approve the CLOB contract.
    """

    def __init__(self, private_key: Optional[str] = None):
        self.private_key = private_key
        self.wallet_address = None
        self.api_key = None
        self.api_secret = None
        self.api_passphrase = None

        if private_key:
            account = Account.from_key(private_key)
            self.wallet_address = account.address
            self.account = account

        self.client = httpx.Client(timeout=15.0)

    # ─── Authentication ──────────────────────────────────────────────────────────

    def derive_api_key(self, nonce: int = 0) -> dict:
        """
        Derive an L2 API key from your wallet signature.
        Call once; store the returned key/secret/passphrase in .env.
        """
        if not self.private_key:
            raise ValueError("Private key required for API key derivation")
        ts = str(int(time.time()))
        msg = ts + "GET" + "/auth/derive-api-key"
        signed = self.account.sign_message(encode_defunct(text=msg))
        sig = signed.signature.hex()

        headers = {
            "POLY_ADDRESS": self.wallet_address,
            "POLY_SIGNATURE": sig,
            "POLY_TIMESTAMP": ts,
            "POLY_NONCE": str(nonce),
        }
        resp = self.client.get(
            f"{CLOB_URL}/auth/derive-api-key",
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        self.api_key = data["apiKey"]
        self.api_secret = data["secret"]
        self.api_passphrase = data["passphrase"]
        return data

    def set_api_credentials(self, api_key: str, api_secret: str, api_passphrase: str):
        """Set pre-derived API credentials (from .env)."""
        self.api_key = api_key
        self.api_secret = api_secret
        self.api_passphrase = api_passphrase

    def _auth_headers(self, method: str, path: str, body: str = "") -> dict:
        if not self.api_key:
            return {}
        ts = str(int(time.time() * 1000))
        msg = ts + method.upper() + path + body
        signed = self.account.sign_message(encode_defunct(text=msg))
        return {
            "POLY_ADDRESS": self.wallet_address,
            "POLY_SIGNATURE": signed.signature.hex(),
            "POLY_TIMESTAMP": ts,
            "POLY_API_KEY": self.api_key,
            "POLY-API-PASSPHRASE": self.api_passphrase,
            "Content-Type": "application/json",
        }

    # ─── Markets ────────────────────────────────────────────────────────────────

    def get_markets(
        self,
        active: bool = True,
        closed: bool = False,
        limit: int = 100,
        offset: int = 0,
        max_markets: int = 500,
    ) -> list[dict]:
        """
        Fetch markets from Gamma API (richer metadata than CLOB).
        Returns markets with condition_id, token IDs, question, etc.
        Capped at max_markets sorted by volume to get the most liquid first.
        """
        all_markets = []
        params = {
            "active": str(active).lower(),
            "closed": str(closed).lower(),
            "limit": limit,
            "offset": offset,
            "order": "volume24hr",
            "ascending": "false",
        }
        while len(all_markets) < max_markets:
            resp = self.client.get(f"{GAMMA_URL}/markets", params=params)
            resp.raise_for_status()
            markets = resp.json()
            if not markets:
                break
            all_markets.extend(markets)
            if len(markets) < limit:
                break
            params["offset"] += limit

        return all_markets[:max_markets]

    def get_market_by_condition(self, condition_id: str) -> dict:
        resp = self.client.get(f"{CLOB_URL}/markets/{condition_id}")
        resp.raise_for_status()
        return resp.json()

    def get_orderbook(self, token_id: str) -> dict:
        """
        Get the full orderbook for a token (YES or NO token).
        Prices are in USDC (0.0–1.0).
        token_id is the ERC-1155 token ID for either YES or NO outcome.
        """
        resp = self.client.get(f"{CLOB_URL}/book", params={"token_id": token_id})
        resp.raise_for_status()
        raw = resp.json()

        # bids = buy orders (sorted descending), asks = sell orders (sorted ascending)
        bids = [(float(b["price"]), float(b["size"])) for b in raw.get("bids", [])]
        asks = [(float(a["price"]), float(a["size"])) for a in raw.get("asks", [])]

        return {
            "token_id": token_id,
            "bids": sorted(bids, reverse=True),
            "asks": sorted(asks),
            "raw": raw,
        }

    def get_best_prices(self, yes_token_id: str, no_token_id: str) -> dict:
        """
        Return best bid/ask for YES and NO tokens.
        We buy at the ask price.
        """
        yes_ob = self.get_orderbook(yes_token_id)
        no_ob = self.get_orderbook(no_token_id)

        best_yes_ask = yes_ob["asks"][0][0] if yes_ob["asks"] else None
        best_yes_bid = yes_ob["bids"][0][0] if yes_ob["bids"] else None
        best_no_ask = no_ob["asks"][0][0] if no_ob["asks"] else None
        best_no_bid = no_ob["bids"][0][0] if no_ob["bids"] else None

        return {
            "yes_token_id": yes_token_id,
            "no_token_id": no_token_id,
            "yes_ask": best_yes_ask,
            "yes_bid": best_yes_bid,
            "no_ask": best_no_ask,
            "no_bid": best_no_bid,
        }

    def get_midpoint_prices(self, condition_id: str) -> dict:
        """Convenience: fetch midpoint prices for a market's condition ID."""
        market = self.get_market_by_condition(condition_id)
        tokens = market.get("tokens", [])
        yes_token = next((t for t in tokens if t.get("outcome") == "Yes"), None)
        no_token = next((t for t in tokens if t.get("outcome") == "No"), None)
        if not yes_token or not no_token:
            return {}
        return self.get_best_prices(yes_token["token_id"], no_token["token_id"])

    # ─── Balances ────────────────────────────────────────────────────────────────

    def get_balance(self) -> float:
        """Return USDC balance available in CLOB."""
        if not self.api_key:
            raise ValueError("API credentials required")
        path = "/data/balance"
        headers = self._auth_headers("GET", path)
        resp = self.client.get(f"{CLOB_URL}{path}", headers=headers)
        resp.raise_for_status()
        return float(resp.json().get("balance", 0))

    # ─── Orders ──────────────────────────────────────────────────────────────────

    def create_order(
        self,
        token_id: str,       # YES or NO token ID
        side: str,           # "BUY" or "SELL"
        price: float,        # limit price in USDC (e.g., 0.45)
        size: float,         # USDC amount (e.g., 10.0 = $10 worth)
        order_type: str = "GTC",  # GTC, FOK, GTD
    ) -> dict:
        """
        Place a CLOB limit order on Polymarket.
        Signs the order with your private key before submission.
        """
        if not self.private_key:
            raise ValueError("Private key required for order placement")

        ts = str(int(time.time() * 1000))
        nonce = ts

        order_body = {
            "tokenID": token_id,
            "side": side,
            "price": str(round(price, 4)),
            "size": str(round(size, 2)),
            "type": order_type,
            "nonce": nonce,
        }

        # Sign the order
        order_str = json.dumps(order_body, separators=(",", ":"), sort_keys=True)
        signed = self.account.sign_message(encode_defunct(text=order_str))
        order_body["signature"] = signed.signature.hex()
        order_body["maker"] = self.wallet_address

        headers = self._auth_headers("POST", "/order", order_str)
        resp = self.client.post(f"{CLOB_URL}/order", headers=headers, json=order_body)
        resp.raise_for_status()
        result = resp.json()
        logger.info(f"Polymarket order placed: {result}")
        return result

    def cancel_order(self, order_id: str) -> dict:
        headers = self._auth_headers("DELETE", f"/order/{order_id}")
        resp = self.client.delete(f"{CLOB_URL}/order/{order_id}", headers=headers)
        resp.raise_for_status()
        return resp.json()

    def get_open_orders(self) -> list[dict]:
        path = "/data/orders"
        headers = self._auth_headers("GET", path)
        resp = self.client.get(
            f"{CLOB_URL}{path}",
            headers=headers,
            params={"maker": self.wallet_address, "state": "OPEN"},
        )
        resp.raise_for_status()
        return resp.json().get("data", [])
