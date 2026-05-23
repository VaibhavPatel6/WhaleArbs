"""
Arbitrage Bot — FastAPI Backend
================================
Serves the dashboard and exposes WebSocket + REST endpoints.

Endpoints:
  GET  /                  → serves frontend HTML
  WS   /ws                → real-time arb stream
  GET  /api/opportunities → current arb opportunities (REST)
  GET  /api/status        → scanner status + balances
  POST /api/execute/{id}  → execute a specific arbitrage
  GET  /api/history       → execution history

Run with:
  uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

import os
import asyncio
import logging
import json
import time
from contextlib import asynccontextmanager
from typing import Optional
from pathlib import Path

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from kalshi_client import KalshiClient
from polymarket_client import PolymarketClient
from arbitrage_engine import (
    MarketSnapshot,
    ArbitrageOpportunity,
    scan_for_arbitrage,
)
from executor import ArbitrageExecutor

load_dotenv("env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "30"))
DEMO_MODE = os.getenv("DEMO_MODE", "false").lower() == "true"
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"  # Safety default: dry run

# ─── Global State ────────────────────────────────────────────────────────────────

state = {
    "opportunities": [],       # list[ArbitrageOpportunity]
    "last_scan": None,
    "scan_count": 0,
    "status": "starting",
    "kalshi_balance": None,
    "poly_balance": None,
    "execution_history": [],
    "error": None,
}

connected_clients: list[WebSocket] = []


# ─── Client Setup ────────────────────────────────────────────────────────────────

def create_kalshi_client() -> Optional[KalshiClient]:
    if DEMO_MODE:
        return None

    api_key_id = os.getenv("KALSHI_API_KEY_ID")
    private_key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH")
    email = os.getenv("KALSHI_EMAIL")
    password = os.getenv("KALSHI_PASSWORD")

    try:
        if api_key_id and private_key_path:
            return KalshiClient(api_key_id=api_key_id, private_key_path=private_key_path)
        elif email and password:
            client = KalshiClient(email=email, password=password)
            client.login()
            return client
    except Exception as e:
        logger.error(f"Kalshi client init failed: {e}")
    return None


def create_polymarket_client() -> Optional[PolymarketClient]:
    if DEMO_MODE:
        return None

    private_key = os.getenv("POLYMARKET_PRIVATE_KEY")
    try:
        if private_key:
            client = PolymarketClient(private_key=private_key)
            api_key = os.getenv("POLYMARKET_API_KEY")
            api_secret = os.getenv("POLYMARKET_API_SECRET")
            api_passphrase = os.getenv("POLYMARKET_API_PASSPHRASE")
            if api_key:
                client.set_api_credentials(api_key, api_secret, api_passphrase)
            return client
        else:
            # Read-only mode
            return PolymarketClient()
    except Exception as e:
        logger.error(f"Polymarket client init failed: {e}")
    return None


# ─── Market Fetching ─────────────────────────────────────────────────────────────

async def fetch_kalshi_snapshots(client: KalshiClient) -> list[MarketSnapshot]:
    """Fetch open Kalshi markets and build MarketSnapshots.
    Uses prices embedded in the market listing response to avoid per-market orderbook calls.
    """
    snapshots = []
    try:
        markets = await asyncio.to_thread(client.get_markets, "open", 200, None, 500)
        for m in markets:
            ticker = m.get("ticker", "")
            title = m.get("title", "") or m.get("subtitle", "")

            # Kalshi market objects include yes_bid/yes_ask/no_bid/no_ask in cents
            yes_bid = m.get("yes_bid")
            yes_ask = m.get("yes_ask")
            no_bid = m.get("no_bid")
            no_ask = m.get("no_ask")

            # Fall back to orderbook if prices missing (some market types omit them)
            if yes_bid is None and yes_ask is None:
                try:
                    prices = await asyncio.to_thread(client.get_best_prices, ticker)
                    yes_bid = int((prices.get("yes_bid") or 0) * 100)
                    yes_ask = int((prices.get("yes_ask") or 0) * 100)
                    no_bid = int((prices.get("no_bid") or 0) * 100)
                    no_ask = int((prices.get("no_ask") or 0) * 100)
                    await asyncio.sleep(0.05)
                except Exception:
                    continue

            if yes_bid is None and yes_ask is None:
                continue

            url = f"https://kalshi.com/markets/{ticker}"
            snap = MarketSnapshot(
                platform="kalshi",
                market_id=ticker,
                title=title,
                yes_ask=yes_ask / 100 if yes_ask is not None else None,
                no_ask=no_ask / 100 if no_ask is not None else None,
                yes_bid=yes_bid / 100 if yes_bid is not None else None,
                no_bid=no_bid / 100 if no_bid is not None else None,
                url=url,
                volume_24h=m.get("volume_24h", 0) or 0,
                close_time=m.get("close_time"),
            )
            snapshots.append(snap)

    except Exception as e:
        logger.error(f"Kalshi fetch error: {e}")

    logger.info(f"Fetched {len(snapshots)} Kalshi snapshots")
    return snapshots


async def fetch_polymarket_snapshots(client: PolymarketClient) -> list[MarketSnapshot]:
    """Fetch active Polymarket markets and build MarketSnapshots."""
    snapshots = []
    try:
        markets = await asyncio.to_thread(client.get_markets, active=True, limit=100)
        for m in markets:
            condition_id = m.get("conditionId", "")
            title = m.get("question", "")

            # Gamma API returns clobTokenIds and outcomes as JSON strings
            try:
                clob_ids = json.loads(m.get("clobTokenIds", "[]"))
                outcomes = json.loads(m.get("outcomes", '["Yes","No"]'))
            except Exception:
                continue
            if len(clob_ids) < 2:
                continue

            yes_idx = next((i for i, o in enumerate(outcomes) if o.lower() in ["yes", "true"]), 0)
            no_idx = next((i for i, o in enumerate(outcomes) if o.lower() in ["no", "false"]), 1)
            yes_token_id = clob_ids[yes_idx]
            no_token_id = clob_ids[no_idx]

            # Use outcomePrices from Gamma API directly — avoids 1000 CLOB calls per scan.
            # These are mid prices; good enough for arb screening.
            try:
                raw_prices = json.loads(m.get("outcomePrices", "[]"))
                yes_price = float(raw_prices[yes_idx]) if len(raw_prices) > yes_idx else None
                no_price = float(raw_prices[no_idx]) if len(raw_prices) > no_idx else None
            except Exception:
                continue

            if yes_price is None or no_price is None:
                continue

            url = f"https://polymarket.com/event/{m.get('slug', condition_id)}"
            snap = MarketSnapshot(
                platform="polymarket",
                market_id=condition_id,
                title=title,
                yes_ask=yes_price,
                no_ask=no_price,
                yes_bid=yes_price,
                no_bid=no_price,
                url=url,
                volume_24h=float(m.get("volumeNum", 0) or 0),
            )
            snap._yes_token_id = yes_token_id
            snap._no_token_id = no_token_id
            snapshots.append(snap)

    except Exception as e:
        logger.error(f"Polymarket fetch error: {e}")

    logger.info(f"Fetched {len(snapshots)} Polymarket snapshots")
    return snapshots


# ─── Demo Data ───────────────────────────────────────────────────────────────────

def generate_demo_opportunities() -> list[ArbitrageOpportunity]:
    """Generate realistic-looking demo arb opportunities for testing the UI."""
    import random
    from arbitrage_engine import MarketSnapshot, ArbitrageOpportunity

    events = [
        ("Will the Fed cut rates in July 2025?", 0.43, 0.38),
        ("Will inflation drop below 2.5% by Q3?", 0.61, 0.32),
        ("Will Trump sign the budget bill before June?", 0.57, 0.36),
        ("Will BTC exceed $100K before July 1?", 0.38, 0.55),
        ("Will Apple announce a new product in June?", 0.72, 0.21),
    ]

    opps = []
    for i, (title, yes_ask, no_ask) in enumerate(events):
        if random.random() < 0.4:  # Only show some of them
            gross = 1.0 - (yes_ask + no_ask)
            if gross > 0.02:
                ka = MarketSnapshot("kalshi", f"FED-{i}", title, yes_ask + 0.01, 1 - yes_ask, yes_ask, 1 - yes_ask - 0.01, f"https://kalshi.com/markets/FED-{i}")
                pm = MarketSnapshot("polymarket", f"cond_{i:04x}", title, no_ask + 0.01, 1 - no_ask, no_ask, 1 - no_ask - 0.01, f"https://polymarket.com/event/fed-{i}")
                opp = ArbitrageOpportunity(
                    id=f"demo_{i}_{int(time.time())}",
                    market_a=ka,
                    market_b=pm,
                    arb_type="buy_yes_A_no_B",
                    yes_platform="kalshi",
                    no_platform="polymarket",
                    yes_market_id=f"FED-{i}",
                    no_market_id=f"cond_{i:04x}",
                    yes_ask=yes_ask,
                    no_ask=no_ask,
                    gross_profit_pct=gross,
                    net_profit_pct=gross - 0.027,
                    similarity_score=0.81 + random.random() * 0.15,
                    title=title,
                )
                opps.append(opp)
    return opps


# ─── Scanner Loop ────────────────────────────────────────────────────────────────

kalshi_client: Optional[KalshiClient] = None
poly_client: Optional[PolymarketClient] = None
executor: Optional[ArbitrageExecutor] = None


async def scanner_loop():
    global kalshi_client, poly_client, executor

    state["status"] = "initializing"
    kalshi_client = create_kalshi_client()
    poly_client = create_polymarket_client()

    if kalshi_client and poly_client:
        executor = ArbitrageExecutor(kalshi_client, poly_client, dry_run=DRY_RUN)

    state["status"] = "scanning"

    while True:
        try:
            state["status"] = "scanning"

            if DEMO_MODE or not (kalshi_client and poly_client):
                logger.info("Running in DEMO mode")
                opportunities = generate_demo_opportunities()
                state["kalshi_balance"] = 1247.50
                state["poly_balance"] = 843.22
            else:
                # Fetch live data
                kalshi_snapshots, poly_snapshots = await asyncio.gather(
                    fetch_kalshi_snapshots(kalshi_client),
                    fetch_polymarket_snapshots(poly_client),
                )

                # Fetch balances
                try:
                    state["kalshi_balance"] = await asyncio.to_thread(kalshi_client.get_balance)
                    state["poly_balance"] = await asyncio.to_thread(poly_client.get_balance)
                except Exception:
                    pass

                opportunities = scan_for_arbitrage(kalshi_snapshots, poly_snapshots)

            state["opportunities"] = opportunities
            state["last_scan"] = time.time()
            state["scan_count"] += 1
            state["status"] = "idle"
            state["error"] = None

            logger.info(f"Scan #{state['scan_count']}: {len(opportunities)} opportunities found")

            # Broadcast to all WebSocket clients
            await broadcast({
                "type": "scan_complete",
                "opportunities": [o.to_dict() for o in opportunities],
                "scan_count": state["scan_count"],
                "last_scan": state["last_scan"],
                "kalshi_balance": state["kalshi_balance"],
                "poly_balance": state["poly_balance"],
                "demo_mode": DEMO_MODE or not (kalshi_client and poly_client),
            })

        except Exception as e:
            logger.error(f"Scanner error: {e}", exc_info=True)
            state["status"] = "error"
            state["error"] = str(e)
            await broadcast({"type": "error", "message": str(e)})

        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


# ─── WebSocket ───────────────────────────────────────────────────────────────────

async def broadcast(message: dict):
    disconnected = []
    for ws in connected_clients:
        try:
            await ws.send_json(message)
        except Exception:
            disconnected.append(ws)
    for ws in disconnected:
        connected_clients.remove(ws)


# ─── App ─────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(scanner_loop())
    yield
    task.cancel()


app = FastAPI(title="Arb Bot", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    connected_clients.append(websocket)
    logger.info(f"WebSocket client connected. Total: {len(connected_clients)}")

    # Send current state immediately on connect
    await websocket.send_json({
        "type": "connected",
        "opportunities": [o.to_dict() for o in state["opportunities"]],
        "scan_count": state["scan_count"],
        "last_scan": state["last_scan"],
        "kalshi_balance": state["kalshi_balance"],
        "poly_balance": state["poly_balance"],
        "status": state["status"],
        "demo_mode": DEMO_MODE or not (kalshi_client and poly_client),
    })

    try:
        while True:
            data = await websocket.receive_json()
            # Handle client messages (e.g. manual scan trigger)
            if data.get("type") == "request_scan":
                await websocket.send_json({"type": "ack", "message": "Scan triggered"})
    except WebSocketDisconnect:
        connected_clients.remove(websocket)
        logger.info(f"WebSocket client disconnected. Total: {len(connected_clients)}")


@app.get("/api/opportunities")
async def get_opportunities():
    return {
        "opportunities": [o.to_dict() for o in state["opportunities"]],
        "last_scan": state["last_scan"],
        "scan_count": state["scan_count"],
        "status": state["status"],
    }


@app.get("/api/status")
async def get_status():
    return {
        "status": state["status"],
        "last_scan": state["last_scan"],
        "scan_count": state["scan_count"],
        "kalshi_balance": state["kalshi_balance"],
        "poly_balance": state["poly_balance"],
        "opportunities_count": len(state["opportunities"]),
        "error": state["error"],
        "dry_run": DRY_RUN,
        "demo_mode": DEMO_MODE,
    }


@app.post("/api/execute/{opportunity_id}")
async def execute_opportunity(opportunity_id: str, background_tasks: BackgroundTasks):
    opp = next((o for o in state["opportunities"] if o.id == opportunity_id), None)
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found or expired")

    if not executor:
        raise HTTPException(status_code=503, detail="Executor not available — check API credentials")

    # Execute in background and stream result via WebSocket
    async def run_and_broadcast():
        result = await executor.execute(opp)
        record = result.to_dict()
        record["opportunity"] = opp.to_dict()
        record["executed_at"] = time.time()
        state["execution_history"].insert(0, record)
        await broadcast({"type": "execution_result", "result": record})

    background_tasks.add_task(run_and_broadcast)
    return {"status": "executing", "opportunity_id": opportunity_id}


@app.get("/api/history")
async def get_history():
    return {"history": state["execution_history"][:50]}


@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    frontend_path = Path(__file__).parent / "index.html"
    if frontend_path.exists():
        return HTMLResponse(frontend_path.read_text())
    return HTMLResponse("<h1>Frontend not found. See /api/opportunities for data.</h1>")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
