# Arb Terminal 🎯

Cross-platform prediction market arbitrage bot. Scans **Kalshi** and **Polymarket** for the same events and detects risk-free arbitrage opportunities. Includes a live dashboard with browser notifications and optional auto-execution.

---

## How It Works

Prediction market arbitrage exists when:

```
YES price on Platform A + NO price on Platform B < $1.00
```

Example:
- Kalshi: "Will the Fed cut rates in July?" → YES @ $0.43
- Polymarket: Same event → NO @ $0.38
- Total cost: **$0.81** | Payout: **$1.00** | Profit: **$0.19 (19%)**

One of the two sides must win, guaranteeing a profit if you hold both.

---

## Quick Start

### 1. Install dependencies

```bash
cd backend
pip install -r requirements.txt
```

### 2. Configure credentials

```bash
cp .env.example .env
# Edit .env with your API keys
```

**To test without real money first**, set `DEMO_MODE=true` in `.env`.  
**DRY_RUN=true** (the default) means the bot finds arbs but never places real orders.

### 3. Start the backend

```bash
cd backend
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 4. Open the dashboard

Open `frontend/index.html` directly in your browser, or serve it:
```bash
cd frontend && python -m http.server 3000
# Then open http://localhost:3000
```

---

## Setting Up API Credentials

### Kalshi

**Option A — RSA Key (recommended)**
1. Go to [kalshi.com](https://kalshi.com) → Account → API Access
2. Generate a key pair:
   ```bash
   openssl genrsa -out kalshi_private_key.pem 2048
   openssl rsa -in kalshi_private_key.pem -pubout -out kalshi_public_key.pem
   ```
3. Upload `kalshi_public_key.pem` to the Kalshi dashboard
4. Copy the Key ID into `.env` as `KALSHI_API_KEY_ID`
5. Set `KALSHI_PRIVATE_KEY_PATH=./kalshi_private_key.pem`

**Option B — Email/Password**
```
KALSHI_EMAIL=you@email.com
KALSHI_PASSWORD=yourpassword
```

### Polymarket

1. Create/import an Ethereum wallet (MetaMask, etc.)
2. Deposit USDC on Polygon network to your wallet
3. Approve the Polymarket CLOB contract on [polymarket.com](https://polymarket.com)
4. Set `POLYMARKET_PRIVATE_KEY=0x...` in `.env` (your wallet's private key)
5. Derive L2 API credentials by running once:
   ```bash
   python -c "
   from polymarket_client import PolymarketClient
   import os; from dotenv import load_dotenv; load_dotenv()
   c = PolymarketClient(os.getenv('POLYMARKET_PRIVATE_KEY'))
   creds = c.derive_api_key()
   print(creds)
   "
   ```
6. Copy the returned `apiKey`, `secret`, and `passphrase` into `.env`

⚠️ **Never commit your `.env` file or private keys to git.**

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| `SCAN_INTERVAL_SECONDS` | `30` | How often to scan for arbs |
| `DEMO_MODE` | `false` | Use fake data; no API keys needed |
| `DRY_RUN` | `true` | Find arbs but don't place orders |
| `MAX_POSITION_USD` | `200` | Max $ per trade leg |
| `MIN_PROFIT_PCT` | `1.5` | Min net profit to alert (%) |

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    Backend (Python)                      │
│                                                          │
│  kalshi_client.py    ──┐                                 │
│  polymarket_client.py ──┤→ arbitrage_engine.py           │
│                         └→ executor.py                   │
│                                   ↓                      │
│                          main.py (FastAPI)               │
│                          ├── REST /api/*                 │
│                          └── WebSocket /ws               │
└───────────────────────────────┬─────────────────────────┘
                                │ WebSocket
┌───────────────────────────────┴─────────────────────────┐
│               Dashboard (frontend/index.html)            │
│  • Live opportunity table                                │
│  • Browser notifications                                 │
│  • Direct links to each market                           │
│  • Execute button per opportunity                        │
│  • Execution history + P&L                              │
└─────────────────────────────────────────────────────────┘
```

---

## Risk Disclaimer

Prediction market arbitrage is generally low-risk when executed correctly, but risks include:
- **Execution risk**: prices may move before both legs fill
- **Liquidity risk**: insufficient volume to fill your position
- **Platform risk**: one platform could pause a market
- **Smart contract risk**: applies to Polymarket (on-chain settlement)

Always start with `DRY_RUN=true` and small position sizes. This software is provided as-is with no warranty.
