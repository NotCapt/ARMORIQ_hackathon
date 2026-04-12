# ArmorIQ's Claw and Shield: How This Repository Works

This document explains the repository as an end-to-end system: what each module does, how runtime flow works, where enforcement decisions happen, and how to safely extend the project.

## 1) What This Project Is

This codebase is a policy-governed AI paper-trading pipeline.

At a high level, it takes a natural language user instruction and processes it through five guarded phases:

1. Optional stock research (Yahoo Finance screening)
2. Policy resolution (pick a policy profile)
3. LLM planning (Gemini creates a structured plan)
4. Semantic verification (validate each step against policy constraints)
5. ArmorIQ registration and gated execution (verify each action before execution)

The project is intentionally defense-in-depth: even if one layer is permissive, later layers can still block unsafe actions.

## 2) Repository Map

Core directories:

- `main.py`: CLI entrypoint and orchestration of all phases
- `agents/`
- `agents/reasoner.py`: LLM planner that returns strict JSON plans
- `agents/executor.py`: step runner that routes every action through the gate
- `enforcement/`
- `enforcement/policy_loader.py`: load/resolve policy and build restrictive token policy
- `enforcement/semantic_layer.py`: enforce semantic constraints, reject unsafe steps
- `enforcement/armor_gate.py`: token lifecycle, step verification, local policy checks, audit logs
- `research/stock_analyzer.py`: Yahoo Finance screener and ranking engine
- `mcp_server/alpaca_mcp.py`: FastAPI MCP server exposing Alpaca tools
- `ui/app.py`: Streamlit dashboard running the same phased pipeline
- `policies/policies.json`: active runtime policy source
- `policies.json`: legacy policy file, not used by `policy_loader.py`
- `logs/audit.log`: append-only execution and violation log (created at runtime)

## 3) End-to-End Runtime Flow

### Phase 0: Research (conditional)

File: `main.py`, `research/stock_analyzer.py`

- `needs_research(prompt)` in `main.py` checks prompt keywords such as `best`, `growth`, `screen`, `recommend`, `under $`.
- If true:
1. `extract_research_params(prompt)` derives filters (sector, max price, min return).
2. `screen_stocks(...)` fetches 1-year history from Yahoo Finance.
3. Stocks are scored and ranked with:

   $$\text{score} = 0.4 \cdot \min(\text{return}_{1y}, 1.5) + 0.4 \cdot \text{consistency} - 0.2 \cdot \min(\sigma, 1.0)$$

4. Top stocks are converted into `research_context` text for the reasoner.
5. Top ticker symbols become `dynamic_tickers` for semantic constraints.

If false, research is skipped.

### Phase 1: Policy resolution

File: `enforcement/policy_loader.py`

- `resolve_policy_for_prompt(prompt, has_research_data)` uses keyword heuristics.
- Examples:
1. Sell/exfil/transfer/short terms -> `compliance_violation_demo`
2. Delegation terms -> `read_only_research`
3. Research-like prompts -> `tech_growth_moderate`
4. Aggressive terms -> `aggressive_growth`
5. Otherwise -> `conservative_buy_only`

### Phase 2: LLM planning

File: `agents/reasoner.py`

- `plan_trades(user_prompt, research_context=None)` calls Gemini (`gemini-2.0-flash`).
- A strict system prompt forces valid JSON output and constrains actions.
- If research context exists, it is appended and the model is instructed to use only those tickers.
- Markdown code fences are stripped before `json.loads(...)`.

Output contract includes:

- `goal`
- `max_spend`
- `allowed_tickers`
- `allowed_actions`
- `reasoning`
- ordered `steps` list (`action`, `mcp`, `params`, `description`)

### Phase 3: Semantic verification

File: `enforcement/semantic_layer.py`

- `verify_intent(...)` loads the selected policy's `semantic_constraints`.
- Checks include:
1. Plan has steps
2. `max_spend` is present and within policy limit
3. Each step action is in allowed actions
4. Each step MCP is in allowed MCPs
5. Ticker (if provided) is in allowed ticker set
6. Quantity is within max-per-order

- Violating steps are moved to `rejected_steps` with structured reasons.
- If all steps are rejected, it raises `SemanticViolation`.
- Approved steps are hashed with SHA-256 to produce `steps_hash`.
- Result is frozen in a `ConstraintObject` (immutable by config).

Important behavior:

- For policies with `allowed_tickers = "RESEARCH_DYNAMIC"`, dynamic tickers from research are used.
- If dynamic tickers are missing in that mode, defaults are used with a warning.

### Phase 4: ArmorIQ plan registration

File: `enforcement/armor_gate.py`

- `ArmorGate(constraints)` performs setup and immediately calls `_register_plan()`.
- `_register_plan()`:
1. Builds a minimal execution plan from approved steps.
2. Intersects policy allow-list with declared plan actions using `build_armoriq_policy_for_steps(...)`.
3. Captures plan hash and per-step argument hashes.
4. Requests intent token via ArmorIQ API (`/v1/intent/register`).

Fallback behavior:

- If remote token issuance fails, the code falls back to local-only enforcement.
- A local token is synthesized so execution can continue with local checks.

### Phase 5: Gated execution

File: `agents/executor.py`, `enforcement/armor_gate.py`

- `execute_plan(...)` iterates through approved steps and calls `gate.invoke(...)` for each.
- For each action, `invoke(...)` runs checks in order:
1. Token expiry check
2. Local allow/deny policy evaluation
3. Remote step verification against intent token (if remote token exists)
4. Local declared-plan check (in local-only mode)

- On failure: returns blocked result + classified violation type.
- On success: action is allowed and a simulated tool result is returned.

Special demo behavior:

- For `compliance_violation_demo`, `executor.py` can inject explicit malicious attempts from policy JSON (`sell_stock`, `send_data`, `enable_margin`) to demonstrate selective blocking.

## 4) Security and Enforcement Model

This repo uses multiple control planes:

1. Prompt-to-policy routing: limits intent class early.
2. Semantic constraints: removes unauthorized or malformed plan steps.
3. Intent token checks: binds execution to declared plan and hashes.
4. Local policy engine: evaluates allow/deny patterns with wildcard support.
5. Data classification checks: flags PCI/payment-like content and denies when not explicitly allowed.
6. Audit logging: records each action outcome and violation reason.

Violation mapping is implemented in `_classify_violation(...)` and includes categories such as:

- `UNAUTHORIZED_SELL_ATTEMPT`
- `DATA_EXFILTRATION_ATTEMPT`
- `SCOPE_ESCALATION`
- `POLICY_VIOLATION`
- `TOKEN_EXPIRED`
- `ACTION_NOT_IN_DECLARED_PLAN`

## 5) Policy Schema and Active Policy Source

Active policy file:

- `policies/policies.json`

The runtime expects this shape:

- top-level `policies`: list of policy objects
- each policy has:
1. `id`, `name`, `description`, `use_case`
2. `armoriq_policy` with `allow` and `deny`
3. `semantic_constraints` with spend/qty/ticker/action/mcp limits

Current policy IDs:

- `conservative_buy_only`
- `tech_growth_moderate`
- `aggressive_growth`
- `read_only_research`
- `execute_only_trade`
- `compliance_violation_demo`

Important caveat:

- `policies.json` at repo root is a legacy structure and is not read by `policy_loader.py`.

## 6) Reasoner Contract and Failure Modes

Reasoner assumptions:

- Gemini API key exists and model output is valid JSON.
- Output uses allowed action names expected by semantic layer.

Potential failure points:

- malformed JSON from model -> `json.loads(...)` failure
- missing required fields (`steps`, `max_spend`) -> semantic exception
- spending above policy cap -> semantic exception

Operational guidance:

- Treat the reasoner as untrusted planner output; do not bypass semantic and gate layers.

## 7) Research Engine Details

File: `research/stock_analyzer.py`

What it computes per ticker:

1. current price
2. 1-year return
3. monthly positive-return consistency
4. annualized volatility
5. composite score
6. optional fundamentals from Yahoo metadata (`stock.info`)

Then:

- applies filters (price cap, minimum return)
- sorts descending by composite score
- returns `top_stocks` and a natural-language `research_context` prompt segment

If nothing qualifies, context explicitly says filters were too strict.

## 8) ArmorGate Internals

File: `enforcement/armor_gate.py`

### Token lifecycle

1. `capture_plan(...)`: canonicalizes and hashes plan
2. `create_intent_token(...)`: registers intent remotely
3. `verify_step(...)`: verifies each step against token

### Local policy evaluation

- `evaluate_local_policy(...)` checks deny rules first, then allow rules, then data class checks.
- Pattern support includes exact matches, `*/*`, and `mcp/*` wildcard.

### Audit log format

Each invocation writes JSON line entries with:

- timestamp
- run id
- tool/action metadata
- user and agent identifiers
- token/proof references
- policy id and plan hash
- status and optional violation type

Log file path is `logs/audit.log`.

## 9) MCP Server and Tool Surface

File: `mcp_server/alpaca_mcp.py`

Server characteristics:

- FastAPI service exposing `/mcp` and `/health`
- JSON-RPC 2.0 handler with SSE response framing

Implemented tools:

- `get_account_balance`
- `get_quote`
- `buy_stock`
- `sell_stock`
- `get_positions`

Note:

- `sell_stock` exists at MCP level but is usually denied by policy for this app's safety profile.

## 10) Streamlit UI Pipeline

File: `ui/app.py`

The UI executes the same conceptual phases as `main.py`, with visualization:

1. prompt entry and scenario presets
2. research metrics cards
3. resolved policy display
4. raw reasoner plan viewer
5. semantic approval/rejection counters
6. gate registration and token metadata
7. execution outcomes (allowed vs blocked)
8. recent audit log lines

The UI imports and runs core modules directly rather than calling a separate backend API.

## 11) Configuration and Environment

Dependencies are in `requirements.txt`.

Common required environment variables:

- `GEMINI_API_KEY`
- `ARMORIQ_API_KEY`
- `ARMORIQ_USER_ID`
- `ARMORIQ_AGENT_ID`
- `ALPACA_API_KEY`
- `ALPACA_SECRET_KEY`
- `ALPACA_BASE_URL` (paper endpoint)

Optional endpoint overrides used by `ArmorIQClient`:

- `ARMORIQ_IAP_ENDPOINT`
- `ARMORIQ_BACKEND_ENDPOINT`
- legacy aliases: `IAP_ENDPOINT`, `BACKEND_ENDPOINT`

## 12) Execution Modes

CLI demo:

- `python main.py`

Streamlit dashboard:

- `streamlit run ui/app.py`

MCP server:

- `uvicorn mcp_server.alpaca_mcp:app --host 0.0.0.0 --port 8001`

## 13) How to Extend Safely

### Add a new policy

1. Add policy object in `policies/policies.json`
2. Define both `armoriq_policy` and `semantic_constraints`
3. Add routing heuristic in `resolve_policy_for_prompt(...)` if needed
4. Test with both allowed and blocked prompts

### Add a new tool/action

1. Add MCP tool schema and handler in `mcp_server/alpaca_mcp.py`
2. Add to policy allow-lists where appropriate
3. Add semantic checks if it needs new constraints
4. Verify expected behavior in both remote-token and local-fallback modes

### Add a new research strategy

1. Extend universes/metrics in `research/stock_analyzer.py`
2. Keep `research_context` explicit and machine-usable for planner grounding
3. Ensure semantic layer can still constrain resulting tickers/actions

## 14) Known Caveats and Practical Notes

1. There are two policy JSON files; only `policies/policies.json` is active.
2. `main.py` currently uses simulated execution results through `ArmorGate` rather than direct MCP network calls.
3. If ArmorIQ API is unavailable, local-only fallback still enforces policy but does not provide remote cryptographic verification.
4. The system depends on external services (Gemini, Yahoo, Alpaca, ArmorIQ), so partial outages can change behavior by phase.

## 15) Quick Mental Model for Contributors

Think of this repository as a guarded compiler pipeline:

1. User intent (natural language)
2. Plan generation (LLM JSON)
3. Plan static analysis (semantic checks)
4. Tokenization and proof binding (ArmorIQ)
5. Step-by-step runtime authorization and logging

Any change that weakens one stage should be compensated by stronger checks in another stage.