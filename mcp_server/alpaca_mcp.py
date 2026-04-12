# mcp_server/alpaca_mcp.py

"""
Alpaca Paper Trading MCP Server.
Implements the ArmorIQ MCP protocol (JSON-RPC 2.0 over SSE).

This server wraps Alpaca's paper trading API as an MCP endpoint
that ArmorIQ can route requests to after verification.
"""

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
import json
import os
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="Alpaca MCP Server", version="1.0.0")

# --- Alpaca Client Setup ---
try:
    import urllib3
    import requests
    urllib3.disable_warnings()
    _orig = requests.Session.request
    def _patched(*args, **kwargs):
        kwargs["verify"] = False
        return _orig(*args, **kwargs)
    requests.Session.request = _patched

    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockSnapshotRequest

    api_key    = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")
    
    trading_client = TradingClient(api_key, secret_key, paper=True)
    data_client = StockHistoricalDataClient(api_key, secret_key)
    alpaca = True
except Exception as e:
    print(f"[AlpacaMCP] Warning: Alpaca client init failed \u2014 {e}")
    trading_client = None
    data_client = None
    alpaca = False


# --- Tool Definitions ---
TOOLS = [
    {
        "name": "get_account_balance",
        "description": "Get current account balance, buying power, and portfolio value",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "get_quote",
        "description": "Get current price quote for a stock ticker",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol (e.g. AAPL, MSFT)"
                }
            },
            "required": ["ticker"]
        }
    },
    {
        "name": "buy_stock",
        "description": "Place a market buy order for a stock",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol"
                },
                "qty": {
                    "type": "integer",
                    "description": "Number of shares to buy"
                }
            },
            "required": ["ticker", "qty"]
        }
    },
    {
        "name": "sell_stock",
        "description": "Place a market sell order for a stock",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol"
                },
                "qty": {
                    "type": "integer",
                    "description": "Number of shares to sell"
                }
            },
            "required": ["ticker", "qty"]
        }
    },
    {
        "name": "get_positions",
        "description": "Get all current open positions in the portfolio",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
]


# --- Tool Handlers ---
def handle_get_account_balance(args: dict) -> dict:
    if not trading_client:
        return {"error": "Alpaca client not initialized"}
    try:
        account = trading_client.get_account()
        return {
            "cash":           str(account.cash),
            "buying_power":   str(account.buying_power),
            "portfolio_value": str(account.portfolio_value),
            "equity":          str(account.equity),
            "status":          str(account.status)
        }
    except Exception as e:
        return {"error": str(e)}

def handle_get_quote(args: dict) -> dict:
    if not data_client:
        return {"error": "Alpaca client not initialized"}
    ticker = args.get("ticker", "").upper()
    try:
        req = StockSnapshotRequest(symbol_or_symbols=[ticker])
        snapshots = data_client.get_stock_snapshot(req)
        snapshot = snapshots.get(ticker)
        if not snapshot:
            return {"ticker": ticker, "error": "No snapshot found"}
            
        return {
            "ticker":      ticker,
            "latest_price": str(snapshot.latest_trade.price) if snapshot.latest_trade else "N/A",
            "bid":          str(snapshot.latest_quote.bid_price) if snapshot.latest_quote else "N/A",
            "ask":          str(snapshot.latest_quote.ask_price) if snapshot.latest_quote else "N/A",
        }
    except Exception as e:
        return {"ticker": ticker, "error": str(e)}


def handle_buy_stock(args: dict) -> dict:
    if not trading_client:
        return {"error": "Alpaca client not initialized"}
    ticker = args.get("ticker", "").upper()
    qty    = int(args.get("qty", 1))
    try:
        req = MarketOrderRequest(
            symbol=ticker,
            qty=qty,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY
        )
        order = trading_client.submit_order(req)
        return {
            "order_id":    str(order.id),
            "ticker":      ticker,
            "qty":         qty,
            "side":        "buy",
            "status":      str(order.status),
            "submitted_at": str(order.submitted_at)
        }
    except Exception as e:
        return {"ticker": ticker, "qty": qty, "error": str(e)}


def handle_sell_stock(args: dict) -> dict:
    if not trading_client:
        return {"error": "Alpaca client not initialized"}
    ticker = args.get("ticker", "").upper()
    qty    = int(args.get("qty", 1))
    try:
        req = MarketOrderRequest(
            symbol=ticker,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY
        )
        order = trading_client.submit_order(req)
        return {
            "order_id":    str(order.id),
            "ticker":      ticker,
            "qty":         qty,
            "side":        "sell",
            "status":      str(order.status),
            "submitted_at": str(order.submitted_at)
        }
    except Exception as e:
        return {"ticker": ticker, "qty": qty, "error": str(e)}


def handle_get_positions(args: dict) -> dict:
    if not trading_client:
        return {"error": "Alpaca client not initialized"}
    try:
        positions = trading_client.get_all_positions()
        return {
            "positions": [
                {
                    "symbol":          str(p.symbol),
                    "qty":             str(p.qty),
                    "current_price":   str(p.current_price),
                    "market_value":    str(p.market_value),
                    "unrealized_pl":   str(p.unrealized_pl),
                    "unrealized_plpc": str(p.unrealized_plpc)
                }
                for p in positions
            ]
        }
    except Exception as e:
        return {"error": str(e)}


TOOL_HANDLERS = {
    "get_account_balance": handle_get_account_balance,
    "get_quote":           handle_get_quote,
    "buy_stock":           handle_buy_stock,
    "sell_stock":          handle_sell_stock,
    "get_positions":       handle_get_positions,
}


# --- SSE / JSON-RPC Helpers ---
def sse_response(data: dict) -> str:
    json_str = json.dumps(data)
    return f"event: message\ndata: {json_str}\n\n"


async def handle_jsonrpc(request_data: dict) -> dict:
    method = request_data.get("method")
    msg_id = request_data.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "alpaca-mcp",
                    "version": "1.0.0"
                }
            }
        }

    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": TOOLS}
        }

    elif method == "tools/call":
        tool_name = request_data["params"]["name"]
        arguments = request_data["params"].get("arguments", {})

        handler = TOOL_HANDLERS.get(tool_name)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32601,
                    "message": f"Tool '{tool_name}' not found"
                }
            }

        result_data = handler(arguments)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result_data)
                    }
                ]
            }
        }

    else:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {
                "code": -32601,
                "message": f"Method '{method}' not found"
            }
        }


@app.post("/mcp")
async def mcp_endpoint(request: Request):
    request_data = await request.json()
    response_data = await handle_jsonrpc(request_data)

    async def stream():
        yield sse_response(response_data)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream"
    )


@app.get("/health")
async def health():
    return {"status": "ok", "mcp": "alpaca-mcp", "version": "1.0.0"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
