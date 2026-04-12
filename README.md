# ArmorIQ's Claw and Shield

ArmorIQ's Claw and Shield is a secure AI paper-trading demo that enforces policy and cryptographic intent checks before any tool action is executed.

The runtime pipeline is:

1. Research (optional, Yahoo Finance screening)
2. Policy resolution
3. LLM reasoning (Gemini)
4. Semantic verification
5. ArmorIQ registration (intent token)
6. Execution through the gate

## Repository Layout

```text
ArmorIQ-s-Claw-and-Shield/
	main.py
	requirements.txt
	policies/
		policies.json            # active policy file used by enforcement/policy_loader.py
	agents/
		reasoner.py              # builds plan JSON with Gemini
		executor.py              # executes approved steps through ArmorGate
	enforcement/
		policy_loader.py         # loads and resolves policy id from prompt
		semantic_layer.py        # validates plan steps and locks constraints
		armor_gate.py            # ArmorIQ client, token/step verification, audit logging
	research/
		stock_analyzer.py        # Yahoo Finance screening and ranking
	mcp_server/
		alpaca_mcp.py            # FastAPI MCP server wrapping Alpaca paper API
	ui/
		app.py                   # Streamlit dashboard for the full pipeline
	logs/
		audit.log                # created at runtime
```

## Prerequisites

- Python 3.10+
- Internet access for Gemini/Yahoo/Alpaca/ArmorIQ calls
- API credentials listed below

Install dependencies:

```bash
pip install -r requirements.txt
```

## Environment Variables

Create a `.env` file in the project root:

```env
ARMORIQ_API_KEY=...
ARMORIQ_USER_ID=...
ARMORIQ_AGENT_ID=...
GEMINI_API_KEY=...
ALPACA_API_KEY=...
ALPACA_SECRET_KEY=...
ALPACA_BASE_URL=https://paper-api.alpaca.markets

# optional overrides
ARMORIQ_IAP_ENDPOINT=https://api.armoriq.ai
ARMORIQ_BACKEND_ENDPOINT=https://api.armoriq.ai
```

Notes:

- The app calls `load_dotenv()`, so `.env` is auto-loaded.
- If ArmorIQ token issuance fails, `ArmorGate` falls back to local-only enforcement.

## Running the Project

Run CLI demo scenarios:

```bash
python main.py
```

Launch Streamlit UI:

```bash
streamlit run ui/app.py
```

Run Alpaca MCP server:

```bash
uvicorn mcp_server.alpaca_mcp:app --host 0.0.0.0 --port 8001
```

Health check endpoint:

```text
GET /health
```

## Policy System

Active policy source: `policies/policies.json`

Policies currently defined:

- `conservative_buy_only`
- `tech_growth_moderate`
- `aggressive_growth`
- `read_only_research`
- `execute_only_trade`
- `compliance_violation_demo`

Policy selection is heuristic and prompt-driven in `enforcement/policy_loader.py`.

## What Is Enforced

Enforcement happens at multiple layers:

- Semantic layer rejects invalid steps (unauthorized action/MCP/ticker/qty).
- ArmorGate checks token expiration, local allow/deny policy, and step verification.
- Every action is audit-logged to `logs/audit.log` with violation type when blocked.

The compliance demo policy can inject known violation attempts (unauthorized sell, exfiltration, scope escalation) to show selective blocking.

## Research Phase

`research/stock_analyzer.py` screens a sector universe using Yahoo Finance and ranks by:

- 1Y return
- monthly consistency
- volatility penalty
- composite score

When research is active, allowed tickers can be dynamically constrained by policy (`RESEARCH_DYNAMIC`).

## Known Quirk

There are two policy JSON files in the repository:

- `policies/policies.json` (used by runtime)
- `policies.json` (legacy structure, not used by `policy_loader.py`)

If you update policy behavior, update `policies/policies.json`.

## Tech Stack

- Google Gemini (`google-genai`) for planning
- ArmorIQ IAP integration via HTTP requests
- Alpaca paper trading API
- FastAPI + Uvicorn (MCP server)
- Streamlit (UI)
- yfinance/pandas/numpy (research)