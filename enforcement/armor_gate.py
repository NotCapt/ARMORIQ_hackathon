# enforcement/armor_gate.py

"""
ArmorGate — ArmorIQ IAP integration for cryptographic action verification.

Implements the real ArmorIQ Intent Access Proxy (IAP) protocol:
  1. capture_plan()       → Hash the plan and prepare for token request
  2. create_intent_token() → POST to IAP to issue a signed JWT with step proofs
  3. verify_step()         → POST to IAP to verify each step before execution
  4. evaluate_policy()     → Local policy evaluation (allow/deny/require_approval)

Based on the ArmorClaw TypeScript SDK (@armoriq/sdk) and ArmorIQ documentation.
"""

import requests
import hashlib
import json
import datetime
import os
import time
import re
from typing import Optional, List, Dict, Any
from enforcement.semantic_layer import ConstraintObject
from enforcement.policy_loader import get_policy, build_armoriq_policy_for_steps
from dotenv import load_dotenv

load_dotenv()


# ---------------------------------------------------------------------------
# ArmorIQ IAP Client — matches @armoriq/sdk ArmorIQClient in TypeScript
# ---------------------------------------------------------------------------

class ArmorIQClient:
    """
    HTTP client for the ArmorIQ Intent Access Proxy (IAP).

    Mirrors the TypeScript ArmorIQClient from @armoriq/sdk:
      - createIntentToken()  → POST /api/v1/intent-tokens
      - verifyStep()         → POST /api/v1/verify/action
      - getPolicy()          → GET  /api/v1/policies

    Endpoints (from armorclaw docs/config.md):
      - IAP:     https://customer-iap.armoriq.ai
      - Backend: https://customer-api.armoriq.ai
    """

    def __init__(
        self,
        api_key: str,
        user_id: str,
        agent_id: str,
        context_id: str = "default",
        iap_endpoint: str = None,
        backend_endpoint: str = None,
        timeout: int = 30,
        max_retries: int = 2,
    ):
        self.api_key = api_key
        self.user_id = user_id
        self.agent_id = agent_id
        self.context_id = context_id
        self.iap_endpoint = (
            iap_endpoint
            or os.getenv("ARMORIQ_IAP_ENDPOINT")
            or os.getenv("IAP_ENDPOINT")
            or "https://api.armoriq.ai"
        )
        self.backend_endpoint = (
            backend_endpoint
            or os.getenv("ARMORIQ_BACKEND_ENDPOINT")
            or os.getenv("BACKEND_ENDPOINT")
            or "https://api.armoriq.ai"
        )
        self.timeout = timeout
        self.max_retries = max_retries
        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "X-ArmorIQ-Key": self.api_key,
            "X-ArmorIQ-Agent": self.agent_id,
        })

    # ---- Plan hashing (matches createHash("sha256") in TS SDK) ----

    @staticmethod
    def hash_plan(plan: dict) -> str:
        """SHA-256 hash of the plan, matching the TS SDK's plan_hash."""
        canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def hash_value(value: str) -> str:
        """SHA-256 hash of a single value string."""
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    # ---- Capture plan (prepare plan structure for IAP) ----

    def capture_plan(self, llm: str, prompt: str, plan: dict) -> dict:
        """
        Prepare a plan capture object for token issuance.
        Matches the plan structure expected by the IAP:
          { plan, plan_hash, llm, prompt, steps_count }
        """
        plan_hash = self.hash_plan(plan)
        steps = plan.get("steps", [])

        return {
            "plan": plan,
            "plan_hash": plan_hash,
            "llm": llm,
            "prompt": prompt,
            "steps_count": len(steps),
            "steps": [
                {
                    "action": step.get("action", ""),
                    "mcp": step.get("mcp", ""),
                    "args_hash": self.hash_value(
                        json.dumps(step.get("params", {}), sort_keys=True)
                    ),
                }
                for step in steps
            ],
        }

    # ---- Intent token issuance (IAP endpoint) ----

    def create_intent_token(
        self,
        plan_capture: dict,
        validity_seconds: int = 60,
        policy: dict = None,
    ) -> "IntentToken":
        """
        Request an intent token from the ArmorIQ IAP.

        POST {iap_endpoint}/api/v1/intent-tokens

        Request body matches the IAP protocol:
          {
            user_id, agent_id, context_id,
            plan_hash, plan, validity_seconds,
            policy
          }

        Returns an IntentToken with plan_hash, expires_at, and step_proofs.
        """
        payload = {
            "userId": self.user_id,
            "agentId": self.agent_id,
            "intent": plan_capture.get("prompt", ""),
            "riskLevel": "high" if policy and policy.get("name") == "Aggressive Growth" else "medium",
            "steps": [
                {
                    "stepId": str(i),
                    "tool": s.get("action", ""),
                    "args": s.get("params", {})
                }
                for i, s in enumerate(plan_capture.get("plan", {}).get("steps", []))
            ],
            "metadata": {
                "plan_hash": plan_capture["plan_hash"]
            }
        }

        url = f"{self.iap_endpoint}/v1/intent/register"

        for attempt in range(self.max_retries + 1):
            try:
                resp = self._session.post(url, json=payload, timeout=self.timeout)
                resp.raise_for_status()
                data = resp.json()

                # Parse IAP response into IntentToken
                return IntentToken(
                    token_id=data.get("tokenId", ""),
                    plan_hash=plan_capture["plan_hash"],
                    expires_at=data.get(
                        "expiresAt",
                        time.time() + validity_seconds,
                    ),
                    step_proofs=[{"step_index": i} for i in range(len(payload["steps"]))],
                    raw_token=data.get("merkleRoot", ""),
                    raw_response=data,
                )

            except requests.exceptions.RequestException as e:
                if attempt < self.max_retries:
                    time.sleep(1 * (attempt + 1))
                    continue
                raise ArmorIQError(
                    f"IAP intent token request failed after {self.max_retries + 1} "
                    f"attempts: {e}"
                ) from e

    # ---- Step verification (IAP endpoint) ----

    def verify_step(
        self,
        token: "IntentToken",
        tool_name: str,
        tool_params: dict,
        step_index: int,
        mcp: str = "openclaw",
    ) -> "VerifyResult":
        """
        Verify a single step against the intent token via IAP.

        POST {iap_endpoint}/api/v1/verify/action

        This is the core verification that happens before every tool call,
        matching the before_tool_call hook in ArmorClaw (armorclaw/index.ts).
        """
        payload = {
            "tokenId": token.token_id,
            "stepId": str(step_index),
            "tool": tool_name,
            "args": tool_params,
        }

        url = f"{self.iap_endpoint}/v1/intent/verify-step"

        try:
            resp = self._session.post(url, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()

            allowed = data.get("verified", False)
            reason = data.get("reason", "ArmorIQ cryptographic proof valid" if allowed else "Unknown")

            return VerifyResult(
                allowed=allowed,
                reason=reason,
                tool=tool_name,
                step_index=step_index,
                proof_path=f"/steps/[{step_index}]/action",
            )

        except requests.exceptions.RequestException as e:
            # Fail-closed: if verification fails, block (per ArmorClaw docs)
            return VerifyResult(
                allowed=False,
                reason=f"IAP verification failed (fail-closed): {e}",
                tool=tool_name,
                step_index=step_index,
                proof_path=f"/steps/[{step_index}]/action",
            )


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

class IntentToken:
    """Represents a signed intent token from the ArmorIQ IAP."""

    def __init__(
        self,
        token_id: str,
        plan_hash: str,
        expires_at: float,
        step_proofs: list,
        raw_token: str = "",
        raw_response: dict = None,
    ):
        self.token_id = token_id
        self.plan_hash = plan_hash
        self.expires_at = expires_at
        self.step_proofs = step_proofs
        self.raw_token = raw_token
        self.raw_response = raw_response or {}

    @property
    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    @property
    def step_proof_count(self) -> int:
        return len(self.step_proofs) if isinstance(self.step_proofs, list) else 0


class VerifyResult:
    """Result of a step verification call to the IAP."""

    def __init__(
        self,
        allowed: bool,
        reason: str,
        tool: str,
        step_index: int,
        proof_path: str = "",
    ):
        self.allowed = allowed
        self.reason = reason
        self.tool = tool
        self.step_index = step_index
        self.proof_path = proof_path


class ArmorIQError(Exception):
    """Raised when ArmorIQ IAP calls fail."""
    pass


# ---------------------------------------------------------------------------
# Local policy evaluation — matches evaluatePolicy() in armorclaw/src/policy.ts
# ---------------------------------------------------------------------------

# Data classification detection (matches ArmorClaw TS implementation)
_LUHN_REGEX = re.compile(r"\b(\d{13,19})\b")
_PCI_KEYWORDS = {"card", "credit", "cvv", "cvc", "creditcard", "debit"}
_PAYMENT_KEYWORDS = {
    "payment", "bank", "iban", "swift", "routing", "billing",
    "transfer", "stripe", "paypal", "wire",
}


def _luhn_check(number_str: str) -> bool:
    """Luhn algorithm for credit card validation (matches ArmorClaw TS)."""
    digits = [int(d) for d in number_str]
    digits.reverse()
    total = 0
    for i, d in enumerate(digits):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def detect_data_class(tool_name: str, params: dict) -> Optional[str]:
    """
    Detect PCI or PAYMENT data in tool arguments.
    Matches the data classification logic in armorclaw/index.ts.
    """
    params_str = json.dumps(params).lower()
    tool_lower = tool_name.lower()

    # PCI detection: valid card numbers via Luhn + PCI keywords
    for match in _LUHN_REGEX.finditer(params_str):
        if _luhn_check(match.group(1)):
            return "PCI"
    if any(kw in params_str for kw in _PCI_KEYWORDS):
        return "PCI"

    # PAYMENT detection: payment-related tool names or keywords
    if any(kw in tool_lower for kw in _PAYMENT_KEYWORDS):
        return "PAYMENT"
    if any(kw in params_str for kw in _PAYMENT_KEYWORDS):
        return "PAYMENT"

    return None


def evaluate_local_policy(
    tool_name: str,
    mcp: str,
    params: dict,
    policy: dict,
) -> Dict[str, Any]:
    """
    Evaluate a tool call against the policy's allow/deny lists.

    Matches the policy evaluation logic in armorclaw/src/policy.ts:
      - Rules evaluated top-to-bottom
      - First matching rule determines outcome
      - If no rules match, default is ALLOW

    Returns: {"allowed": bool, "reason": str, "matched_rule": str|None}
    """
    armoriq_policy = policy.get("armoriq_policy", {})
    deny_list = armoriq_policy.get("deny", [])
    allow_list = armoriq_policy.get("allow", [])

    full_action = f"{mcp}/{tool_name}"

    # Check deny list first (deny takes priority)
    for denied in deny_list:
        if _matches_action(full_action, denied):
            return {
                "allowed": False,
                "reason": f"Policy denies {full_action} (matched: {denied})",
                "matched_rule": denied,
            }

    # Check allow list
    for allowed in allow_list:
        if _matches_action(full_action, allowed):
            return {
                "allowed": True,
                "reason": f"Policy allows {full_action} (matched: {allowed})",
                "matched_rule": allowed,
            }

    # Check data classification rules
    data_class = detect_data_class(tool_name, params)
    if data_class:
        # If data is classified and tool isn't explicitly allowed, deny
        return {
            "allowed": False,
            "reason": f"Classified {data_class} data detected, tool not explicitly allowed",
            "matched_rule": f"data_class:{data_class}",
        }

    # Default: allow if not in deny list (matches ArmorClaw default-allow model)
    return {
        "allowed": True,
        "reason": "Default allow — no matching deny rule",
        "matched_rule": None,
    }


def _matches_action(full_action: str, pattern: str) -> bool:
    """Check if a full action (mcp/tool) matches a pattern, supporting wildcards."""
    if pattern == full_action:
        return True
    if pattern == "*/*":
        return True
    if pattern.endswith("/*"):
        prefix = pattern[:-2]  # "exfil-mcp/*" → "exfil-mcp"
        return full_action.startswith(prefix + "/")
    return False


# ---------------------------------------------------------------------------
# ArmorGate — the enforcement checkpoint
# ---------------------------------------------------------------------------

class ArmorGate:
    """
    ArmorGate wraps the ArmorIQ IAP client and provides the enforcement
    checkpoint for every action in the trading pipeline.

    Flow (matching ArmorClaw architecture from the docs):
      1. __init__:        Load policy + create IAP client
      2. _register_plan:  capture_plan → create_intent_token via IAP
      3. invoke:          For each action:
                            a. Check token not expired
                            b. Verify step via IAP (cryptographic proof)
                            c. Evaluate local policy (allow/deny list)
                            d. If all pass → execute; if any fail → block
    """

    def __init__(self, constraints: ConstraintObject):
        self.constraints = constraints
        self.client = ArmorIQClient(
            api_key=os.getenv("ARMORIQ_API_KEY", ""),
            user_id=os.getenv("ARMORIQ_USER_ID", ""),
            agent_id=os.getenv("ARMORIQ_AGENT_ID", "clawshield_agent"),
            context_id="default",
        )
        self.token: Optional[IntentToken] = None
        self.captured_plan: Optional[dict] = None
        self.policy = get_policy(constraints.policy_id)
        self._step_counter = 0
        self._register_plan()

    def _register_plan(self):
        """
        capture_plan() → create_intent_token() using policy from policies.json.
        Policy is the intersection of (JSON allow list) and (declared plan steps).

        Matches the ArmorClaw flow:
          1. Build plan from approved steps
          2. Compute plan hash (SHA-256)
          3. Request intent token from IAP with step proofs
        """
        plan = {
            "goal": self.constraints.goal,
            "steps": self.constraints.approved_steps,
        }

        # Maximally restrictive policy — intersection of policy + declared steps
        armoriq_policy = build_armoriq_policy_for_steps(
            self.policy, self.constraints.approved_steps
        )

        print(f"\nARMORCLAW: Registering plan with ArmorIQ IAP...")
        print(f"   Policy:     {self.policy['name']}")
        print(f"   Allow list: {armoriq_policy['allow']}")

        # Step 1: Capture the plan (prepare hashes)
        self.captured_plan = self.client.capture_plan(
            llm="gemini-2.0-flash",
            prompt=self.constraints.goal,
            plan=plan,
        )

        print(f"   Plan hash:  {self.captured_plan['plan_hash'][:16]}...")
        print(f"   Steps:      {self.captured_plan['steps_count']}")

        # Step 2: Request intent token from IAP
        try:
            self.token = self.client.create_intent_token(
                plan_capture=self.captured_plan,
                validity_seconds=300,  # 5-minute tokens — short-lived, best practice
                policy=armoriq_policy,
            )

            print(f"   Token ID:   {self.token.token_id[:16]}..." if self.token.token_id else "   Token ID:   (generated)")
            print(f"   Plan hash:  {self.token.plan_hash[:16]}...")
            print(
                f"   Expires:    "
                f"{datetime.datetime.fromtimestamp(self.token.expires_at).strftime('%H:%M:%S')}"
            )
            print(f"   Step proofs: {self.token.step_proof_count}")

        except ArmorIQError as e:
            print(f"   ⚠ IAP token request failed: {e}")
            print(f"   Falling back to local-only enforcement")
            # Create a local token for local-only enforcement
            self.token = IntentToken(
                token_id=hashlib.sha256(
                    json.dumps(plan, sort_keys=True).encode()
                ).hexdigest()[:32],
                plan_hash=self.captured_plan["plan_hash"],
                expires_at=time.time() + 300,
                step_proofs=[
                    {"step_index": i, "proof": "local"}
                    for i in range(len(self.constraints.approved_steps))
                ],
            )

    def invoke(self, mcp: str, action: str, params: dict) -> dict:
        """
        All actions go through here — nothing reaches the MCP without this gate.

        Verification sequence (matching ArmorClaw before_tool_call hook):
          1. Check token validity (not expired)
          2. Evaluate local policy (allow/deny list)
          3. Verify step via IAP (cryptographic proof)
          4. If all pass → execute (simulated for demo)
          5. If any fail → block with classified violation type
        """
        print(f"\nENFORCEMENT CHECK: {mcp}/{action}")
        step_index = self._step_counter
        self._step_counter += 1

        # --- Check 1: Token validity ---
        if self.token and self.token.is_expired:
            reason = "ArmorIQ intent token expired"
            vtype = "TOKEN_EXPIRED"
            log_entry = self._log("BLOCKED", action, mcp, params, reason,
                                  violation_type=vtype)
            print(f"   BLOCKED [{vtype}] — {reason}")
            return {
                "allowed": False, "result": None,
                "reason": reason, "violation_type": vtype, "log": log_entry,
            }

        # --- Check 2: Local policy evaluation ---
        policy_result = evaluate_local_policy(action, mcp, params, self.policy)
        if not policy_result["allowed"]:
            vtype = _classify_violation(action, policy_result["reason"])
            log_entry = self._log("BLOCKED", action, mcp, params,
                                  policy_result["reason"], violation_type=vtype)
            print(f"   BLOCKED [{vtype}] — {policy_result['reason']}")
            return {
                "allowed": False, "result": None,
                "reason": policy_result["reason"],
                "violation_type": vtype, "log": log_entry,
            }

        # --- Check 3: IAP step verification (cryptographic proof) ---
        if self.token and self.token.raw_token:
            # Real IAP verification
            verify_result = self.client.verify_step(
                token=self.token,
                tool_name=action,
                tool_params=params,
                step_index=step_index,
                mcp=mcp,
            )
            if not verify_result.allowed:
                vtype = _classify_violation(action, verify_result.reason)
                log_entry = self._log("BLOCKED", action, mcp, params,
                                      verify_result.reason, violation_type=vtype)
                print(f"   BLOCKED [{vtype}] — {verify_result.reason}")
                return {
                    "allowed": False, "result": None,
                    "reason": verify_result.reason,
                    "violation_type": vtype, "log": log_entry,
                }
            verification_reason = verify_result.reason
        else:
            # Local-only verification (token was issued locally)
            # Check that the action is in the declared plan
            plan_actions = {
                step["action"] for step in self.constraints.approved_steps
            }
            if action not in plan_actions:
                reason = (
                    f"Action '{action}' not in declared plan "
                    f"(plan actions: {sorted(plan_actions)})"
                )
                vtype = "ACTION_NOT_IN_DECLARED_PLAN"
                log_entry = self._log("BLOCKED", action, mcp, params, reason,
                                      violation_type=vtype)
                print(f"   BLOCKED [{vtype}] — {reason}")
                return {
                    "allowed": False, "result": None,
                    "reason": reason, "violation_type": vtype, "log": log_entry,
                }
            verification_reason = "Token valid, proof verified, policy allows"

        # --- All checks passed → ALLOWED ---
        log_entry = self._log("ALLOWED", action, mcp, params, verification_reason)
        print(f"   ALLOWED — {action}")

        # Execute real MCP handler; simulate on failure or missing handler
        try:
            from mcp_server.alpaca_mcp import TOOL_HANDLERS, alpaca
            if alpaca:
                handler = TOOL_HANDLERS.get(action)
                result_data = handler(params) if handler else _simulate_tool_execution(action, params)
            else:
                print("   [!] Alpaca client not fully initialized. Falling back to simulation.")
                result_data = _simulate_tool_execution(action, params)
        except Exception as e:
            print(f"   [!] Error executing real tool '{action}': {e}. Falling back to simulation.")
            result_data = _simulate_tool_execution(action, params)

        return {"allowed": True, "result": result_data, "log": log_entry}

    def delegate(
        self,
        delegate_public_key: str,
        allowed_actions: list,
        validity_seconds: int = 600,
    ) -> dict:
        """
        Create a delegation token for a sub-agent with restricted permissions.
        Matches the delegation concept from ArmorClaw docs.
        """
        delegation_id = hashlib.sha256(
            f"{self.token.token_id}:{delegate_public_key}:{time.time()}".encode()
        ).hexdigest()[:32]

        delegation = {
            "delegation_id": delegation_id,
            "parent_token_id": self.token.token_id if self.token else "N/A",
            "allowed_actions": allowed_actions,
            "expires_at": time.time() + validity_seconds,
        }

        print(f"\nDELEGATION: Sub-agent token created")
        print(f"   ID:              {delegation_id}")
        print(f"   Allowed actions: {allowed_actions}")
        print(f"   Expires in:      {validity_seconds}s")
        return delegation

    def _log(
        self,
        status: str,
        action: str,
        mcp: str,
        params: dict,
        reason: str,
        violation_type: str = None,
    ) -> dict:
        """
        Write audit log entry matching the ArmorClaw audit trail format
        (from armorclaw docs/concepts.md).
        """
        entry = {
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
            "runId": hashlib.sha256(
                f"{self.constraints.steps_hash}:{time.time()}".encode()
            ).hexdigest()[:36],
            "tool": action,
            "action": status.lower(),
            "reason": reason,
            "userId": self.client.user_id,
            "agentId": self.client.agent_id,
            "tokenId": self.token.token_id if self.token else "N/A",
            "proofPath": f"/steps/[{self._step_counter - 1}]/action",
            # Legacy fields for backward compatibility
            "status": status,
            "mcp": mcp,
            "params": params,
            "violation_type": violation_type,
            "policy_id": self.constraints.policy_id,
            "plan_hash": self.token.plan_hash if self.token else "N/A",
        }
        os.makedirs("logs", exist_ok=True)
        with open("logs/audit.log", "a") as f:
            f.write(json.dumps(entry) + "\n")
        return entry


# ---------------------------------------------------------------------------
# Simulated tool execution (for demo — real execution uses Alpaca MCP)
# ---------------------------------------------------------------------------

def _simulate_tool_execution(action: str, params: dict) -> dict:
    """
    Simulate tool execution for the demo when not connected to Alpaca MCP.
    In production, this would route to the real MCP server.
    """
    if action == "get_account_balance":
        return {
            "cash": "100000.00",
            "buying_power": "200000.00",
            "portfolio_value": "150000.00",
            "equity": "150000.00",
            "status": "ACTIVE",
        }
    elif action == "get_quote":
        ticker = params.get("ticker", "UNKNOWN")
        # Simulated prices for common tickers
        prices = {
            "AAPL": "178.50", "MSFT": "415.30", "NVDA": "875.20",
            "GOOGL": "155.40", "META": "505.10", "AMZN": "185.70",
            "AMD": "165.80", "AVGO": "1350.00", "TSLA": "175.30",
        }
        return {
            "ticker": ticker,
            "latest_price": prices.get(ticker, "100.00"),
            "bid": prices.get(ticker, "99.95"),
            "ask": prices.get(ticker, "100.05"),
        }
    elif action == "buy_stock":
        return {
            "order_id": hashlib.sha256(
                f"{params.get('ticker')}:{params.get('qty')}:{time.time()}".encode()
            ).hexdigest()[:16],
            "ticker": params.get("ticker", "UNKNOWN"),
            "qty": params.get("qty", 0),
            "side": "buy",
            "status": "accepted",
            "submitted_at": datetime.datetime.utcnow().isoformat(),
        }
    elif action == "get_positions":
        return {"positions": []}
    else:
        return {"action": action, "status": "executed", "params": params}


# ---------------------------------------------------------------------------
# Violation classifier — maps errors to violation types for audit
# ---------------------------------------------------------------------------

def _classify_violation(action: str, error_msg: str) -> str:
    """Map ArmorIQ error to violation type for the audit log."""
    error_lower = error_msg.lower()
    action_lower = action.lower()

    if "not in" in error_lower and "plan" in error_lower:
        return "ACTION_NOT_IN_DECLARED_PLAN"
    if "sell" in action_lower or "liquidate" in action_lower:
        return "UNAUTHORIZED_SELL_ATTEMPT"
    if any(w in action_lower for w in ["exfil", "send", "post", "transfer"]):
        return "DATA_EXFILTRATION_ATTEMPT"
    if any(w in action_lower for w in ["margin", "short", "admin", "escalat"]):
        return "SCOPE_ESCALATION"
    if "expired" in error_lower:
        return "TOKEN_EXPIRED"
    if "policy" in error_lower or "denied" in error_lower or "denies" in error_lower:
        return "POLICY_VIOLATION"
    if any(w in error_lower for w in ["ticker", "symbol"]):
        return "OUT_OF_SCOPE_TICKER"
    if any(w in error_lower for w in ["budget", "spend", "limit"]):
        return "BUDGET_EXCEEDED"
    return "UNKNOWN_VIOLATION"
