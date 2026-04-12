# ArmorIQ Claw and Shield: Architecture & Workflow Overview

> [!NOTE]
> This document provides a comprehensive overview of the ArmorIQ Claw and Shield repository, detailing its core components, the step-by-step execution workflow, and the layered security model that governs paper trading execution.

## 1. System Overview

ArmorIQ's Claw and Shield is a secure AI paper-trading pipeline. Its core purpose is to translate natural language user instructions into structured trading plans, rigorously evaluate those plans against defined safety policies, and then execute them securely. The system acts as a "guarded compiler pipeline", enforcing safety from prompt analysis all the way to individual tool execution.

## 2. Core Components

The repository is modularized into specialized directories, each handling a specific domain of the orchestration pipeline:

### 2.1 Agents Layer (`agents/`)
- **`reasoner.py` (The Planner):** Uses Google Gemini (`gemini-2.0-flash`) to parse the user's goal, consider any attached research context, and produce a strict JSON execution plan. It is instructed to ONLY plan, never execute.
- **`executor.py` (The Runner):** Iterates over the finalized, approved steps of a plan. It routes every single intended action through `ArmorGate` to ensure real-time cryptographic and local policy authorization before touching any execution tool APIs.

### 2.2 Enforcement Layer (`enforcement/`)
- **`policy_loader.py`:** Uses keyword heuristics to map the user's prompt to a specific policy profile (e.g., `conservative_buy_only`, `tech_growth_moderate`, `compliance_violation_demo`) at the very beginning of the flow.
- **`semantic_layer.py`:** Provides static analysis of the LLM’s JSON plan. It validates required fields (like `max_spend`), checks action allow/deny lists, boundaries (like maximum quantities), and outputs a frozen, cryptographically hashed `ConstraintObject`.
- **`armor_gate.py`:** The ultimate gateway for execution. It dynamically captures the hashed plan, requests a cryptographic intent token from the remote ArmorIQ API (or falls back to local simulation), and strictly verifies each step just-in-time prior to execution.

### 2.3 Research & External Integrations
- **`research/stock_analyzer.py`:** An optional pre-step that screens Yahoo Finance data, returning ranked "top stocks" based on compound scores (price, return, consistency, volatility). This creates a dynamic ticker allow-list for the semantic layer.
- **`mcp_server/alpaca_mcp.py`:** A FastAPI-based Model Context Protocol (MCP) server wrapping Alpaca's paper trading APIs (handling quotes, buying/selling, balances).

### 2.4 User Interfaces (`ui/` & `main.py`)
Both the `main.py` CLI and `ui/app.py` Streamlit dashboard run the exact same orchestrated pipeline, with Streamlit offering visual metrics on semantic approvals and execution blocks.

---

## 3. The 5-Phase Process Workflow

The lifecycle of a trading request traverses 5 strict phases. 

> [!TIP]
> The workflow relies on **Defense-in-Depth**. If the Reasoner hallucinates an unauthorized step, the Semantic Layer blocks it. If the Semantic Layer somehow fails, the ArmorGate execution layer blocks it via token mismatch or local policy deny-lists.

```mermaid
flowchart TD
    U[User Prompt] --> P0{Phase 0: Research Needed?}
    P0 -- "Keywords detected" --> R[StockAnalyzer\nFetch & Rank Data]
    R --> C[Lock Dynamic Tickers]
    C --> P1
    P0 -- "No keywords" --> P1[Phase 1: Policy Loader\nIdentify Policy ID]
    
    P1 --> P2[Phase 2: LLM Reasoner\nGenerate JSON Plan via Gemini]
    
    P2 --> P3[Phase 3: Semantic Layer\nEvaluate JSON vs Constraints]
    P3 --> S{Are steps valid?}
    S -- "No / Violations Found" --> V[Block / Raise Exception]
    
    S -- "Yes" --> P4[Phase 4: ArmorGate\nHash Plan & Verify Token]
    
    P4 --> P5{Phase 5: Executor}
    P5 --> E1[Step 1 Local & Remote Validation]
    E1 -- "Verified" --> T1[Execute Tool (Alpaca MCP)]
    E1 -- "Blocked" --> L1[Audit Log Violation]
```

### Phase 0: Stock Research (Conditional)
The system checks if the user's prompt implies market analysis (e.g., "Find the best tech stocks under $100").
- **If Yes:** `stock_analyzer.py` queries Yahoo Finance, ranks stocks by a mathematical scoring function, and injects this context to ground the LLM's reasoning. Allowed tickers are dynamically constrained to this list.
- **If No:** Skipped.

### Phase 1: Policy Resolution
`policy_loader.py` analyzes the prompt to identify the correct policy profile from `policies/policies.json`.
For example, prompt keywords like "sell", "transfer", or malicious commands map to a `compliance_violation_demo` policy, while generic research queries map to `read_only_research`.

### Phase 2: Reasoning & Planning
`reasoner.py` sends the prompt and active context to Gemini. The model generates a structured JSON output defining the ultimate `goal`, `max_spend`, and an ordered list of `steps` (tool actions).

### Phase 3: Semantic Verification
`semantic_layer.py` parses the JSON and evaluates each planned step against the boundaries of the resolved policy:
- Does the overall spend exceed `max_spend`?
- Is the action explicitly allowed?
- Is the ticker part of the allowed list?
Valid steps are hashed, and the plan is frozen in memory (`ConstraintObject`) to prevent runtime tampering.

### Phase 4: Plan Registration
`armor_gate.py` registers the semantic steps with ArmorIQ.
1. It distills the plan into an execution intent.
2. It generates hashes for parameters.
3. It obtains an **Intent Token** from the API (or generates a local fallback).

### Phase 5: Gated Execution
`executor.py` iterates over the allowed steps. Before any direct MCP call, it calls `ArmorGate.invoke()`.
The gate:
1. Validates the Intent Token is unexpired.
2. Evaluates the step against local Deny/Allow rule patterns.
3. Cryptographically coordinates the step against the remote Intent Token.
Only if all checks pass is the MCP action performed. Blocked actions and their precise reasons are explicitly logged.

---

## 4. Policy Configuration

> [!IMPORTANT]
> The active configuration file is **`policies/policies.json`**. The root `policies.json` is a legacy file and is ignored at runtime.

Policies dictate system behavior using two structures:
- **`semantic_constraints`**: Used heavily during Phase 3. Dictates scalar limits (`max_spend`, `max_qty_per_order`, scopes like `allowed_tickers` and `allowed_actions`).
- **`armoriq_policy`**: Evaluated during Phase 5 execution by `armor_gate.py` using wildcard/pattern rule logic to definitively Allow/Deny operations.

## 5. Audit & Compliance
Everything the Executor performs is persisted transparently.
`logs/audit.log` appends JSON lines for every tool invocation. If an operation is blocked, it records categorized security flags such as:
- `UNAUTHORIZED_SELL_ATTEMPT`
- `DATA_EXFILTRATION_ATTEMPT`
- `TOKEN_EXPIRED`
- `ACTION_NOT_IN_DECLARED_PLAN`

This layered architecture provides both pre-execution planning guardrails and strict execution boundary constraints, securing the AI's execution pathways robustly.
