---
description: "Configure Amortia's 6 pricing engines (fixed, tiered, EIP-1559, Virtual AMM, Latency PID, Priority Lanes) and 6 metering schedules for AI agents."
math: true
---

# Dynamic Pricing, Metering & Spend Firewall

Amortia separates pricing into two **orthogonal, composable axes**:

1. **Pricing Engine (`AMORTIA_PRICING`)** — *how the base unit price evolves* (`fixed`, `tiered`, `eip1559`, `amm`, `latency_pid`, `priority_lanes`).
2. **Metering Schedule (`AMORTIA_METERING`)** — *what is measured per request* (`per_call`, `per_tool`, `token_asymmetric`, `cost_plus`, `outcome`, or `legacy_output`).

Any pricing engine composes cleanly with any metering schedule (e.g. `fixed` + `per_tool`, `tiered` + `per_call`, `latency_pid` + `token_asymmetric`, `priority_lanes` + `outcome`, or `fixed` + `cost_plus`).

---

## Axis 1: Pricing Engines (`amortia.core.pricing`)

| Mode | Engine Class | Best For | Behavior |
| :--- | :--- | :--- | :--- |
| **`fixed`** | `FixedPricingEngine` | Predictable B2B APIs & internal FinOps budgets | Constant unit price ($p_t = p_0$), zero congestion drift |
| **`tiered`** | `TieredPricingEngine` | Freemium MCP tools, volume discounts, or progressive surge brackets | Graduated call-count brackets (`per_client` or `global`), supports $0$-cost free tiers |
| **`eip1559`** | `EIP1559Controller` | Shared LLM/MCP endpoints with bursty traffic | Utilization-adaptive epoch fee adjustment with proven stability bound ($0 < \delta \le 0.25$) |
| **`amm`** | `VirtualAMMPool` | Hard-bounded GPU slots & sandbox containers | Convex constant-product bonding curve ($V \cdot R = k$) preventing capacity saturation |
| **`latency_pid`** | `LatencyPIDController` | Heavy-tailed LLM / reasoning / RAG queues with strict p95 SLAs | Tail-latency PID feedback loop ($\mathrm{p95}_t$ vs. $L^*$) with anti-windup & $\pm 25\%$ step clamp |
| **`priority_lanes`** | `PriorityLaneController` | Latency-sensitive DeFi, trading & incident agents sharing queues with batch jobs | EIP-1559 base fee + explicit SLA lane tips (`economy`, `standard`, `urgent`) + priority queue jumping |

### 1. Fixed Rate (`pricing="fixed"`)
Charges an exact constant base fee $p_t = p_0$ across every epoch while preserving full W3C DID identity, spend caps, kill-switches, and signed SHA-256 receipts.

```bash
amortia-proxy --target http://127.0.0.1:8000 \
  --pricing fixed --metering per_call --base-fee-wei 2000
```

### 2. Tiered Brackets (`pricing="tiered"`)
Supports both **freemium + volume discounts** and **progressive anti-abuse surge tiers**, tracked per client wallet (`--tier-scope per_client`, default) or globally (`--tier-scope global`):

```bash
# First 100 calls FREE (0), calls 101–1,000 at 500, calls 1,001+ at 200
amortia-proxy --target http://127.0.0.1:8000 \
  --pricing tiered --tiers "100:0,1000:500,*:200" --tier-scope per_client
```

Free-tier ($0$-cost) calls still emit provider-signed SHA-256 `output_hash` receipts; as soon as a client crosses a bracket boundary, `amortia-proxy` returns an updated HTTP `402` quote and `EconomicMCPClient` renegotiates automatically.

### 3. EIP-1559 Utilization Controller (`pricing="eip1559"`)
Updates the per-unit base fee $p_t$ at the end of each call epoch window (`epoch_calls_window`) based on observed utilization $u_t$ relative to target utilization $u^*$:

$$
p_{t+1} = \max\!\left(p_{\min},\; p_t \left(1 + \delta \cdot \frac{u_t - u^*}{u^*}\right)\right)
$$

By default, `EIP1559Controller` enforces $0 < \delta \le 0.25$ (default $\delta = 0.125$, matching Ethereum's EIP-1559 elasticity and guaranteeing $\delta\eta < 2$ damped stability without oscillatory chaos).

### 4. Virtual-AMM Bonding Curve (`pricing="amm"`)
Protects **hard-bounded resources** with a constant-product invariant $V \cdot R = k$, where $R(t) = \max(R_{\min},\; R_0 - N(t))$ tracks remaining capacity slots and $N(t)$ is live **in-flight concurrency** (active + queued calls). As proved in [Technical Note #09](https://amortia.cloud/research/pricing-metering-matrix.html) (Proposition 1), reserving capacity on request *entry* via `hold_capacity()` / `acquire_capacity()` and replenishing on *exit* makes the instantaneous spot price track Little's Law ($\mathbb{E}[N] = \lambda\,\mathbb{E}[S]$) with **zero epoch lag**:

$$
p(t) = \frac{V(t)}{R(t)} = p_0 \left(\frac{R_0}{R_0 - N(t)}\right)^2, \qquad \operatorname{cost}(u) = \frac{V \cdot u}{R - u}
$$

Because $N(t)$ captures *both* sub-second arrival bursts ($\lambda$) and slow heavy-tailed reasoning jobs ($\mathbb{E}[S]$) simultaneously, `VirtualAMMPool` achieves **84.5% macro-average Oracle welfare (95.3% under surge)** across all four TN-09 regimes. In `amortia v0.5.1+`, `amortia-proxy` automatically wraps both standard JSON-RPC calls and long-lived SSE streams in `state.amm_capacity_slot()` and exports the live gauge `amortia_proxy_in_flight_units` at `GET /metrics`.

### 5. Tail-Latency Velocity-Form PI Controller (`pricing="latency_pid"`)
Call-count `eip1559` treats a 20 ms cache lookup and a 10-second reasoning prompt identically. `LatencyPIDController` instead maintains an epoch-sampled sliding window of observed upstream latencies, computes the live **p95 tail latency** $\mathrm{p95}_t$, and regulates unit price around $L_{\text{ctrl}} = h \cdot L^*$ (default headroom $h = 0.75$ on CLI) using **velocity-form log-price PI** ($K_i = 0$ by default, avoiding multiplicative double-integrator lag proved in [Technical Note #05](https://amortia.cloud/research/latency-pid-vs-eip1559.html)) plus **zero-traffic idle decay** ($15\%/\text{epoch}$):

$$
\begin{aligned}
e_t &= \frac{\mathrm{p95}_t - L_{\text{ctrl}}}{L_{\text{ctrl}}}, \qquad L_{\text{ctrl}} = h \cdot L^* \\
u_t &= \operatorname{clip}\!\left(K_p e_t + K_i I_t + K_d (e_t - e_{t-1}),\; -0.25,\; +0.25\right) \qquad (K_p = 0.14,\; K_i = 0,\; K_d = 0.28) \\
p_{t+1} &= \begin{cases}
\max\!\left(p_{\min},\; p_t (1 - \delta_{\text{idle}})\right) & \text{if } 0 \text{ completions in epoch (prevents zero-traffic freeze)} \\
\operatorname{clip}\!\left(p_t (1 + u_t),\; p_{\min},\; p_{\max}\right) & \text{otherwise}
\end{cases}
\end{aligned}
$$

```bash
amortia-proxy --target http://127.0.0.1:8000 \
  --pricing latency_pid --target-latency-ms 1000 \
  --pid-epoch-seconds 1.0 --pid-headroom 0.75 --metering token_asymmetric
```

### 6. Priority SLA Lanes (`pricing="priority_lanes"`)
Activates the `min_tip_wei` quote field into explicit priority lanes (`economy`, `standard`, `urgent`) backed by an EIP-1559 base fee plus additive priority tips. When `--max-concurrent` is configured, `AsyncPriorityGate` orders queued requests by $(\text{rank},\; -\text{tip},\; \text{seq})$ so `urgent` agents jump ahead of batch scrapers (benchmarked in [Technical Note #06](https://amortia.cloud/research/priority-lanes-isolation.html): 99.8% Urgent SLA at 135% overload, 9.50× faster live `asyncio` urgent p95 at 0.71 µs/op):

$$
p_{\ell} = p_{\text{base}} + \mathrm{tip}_{\ell} = p_{\text{base}} \cdot (1 + \tau_{\ell}), \qquad \tau_{\text{economy}} = 0,\quad \tau_{\text{standard}} = 0.25,\quad \tau_{\text{urgent}} = 1.0
$$

Clients request a lane via `X-Amortia-Priority: urgent` (or `client.call_tool(..., priority="urgent")`):

```bash
amortia-proxy --target http://127.0.0.1:8000 \
  --pricing priority_lanes --priority-lanes "economy=0,standard=0.25,urgent=1.0" --max-concurrent 4
```

---

## Axis 2: Metering Schedules (`amortia.core.metering`)

| Mode | CLI / Env Var | How Cost Is Calculated |
| :--- | :--- | :--- |
| **`per_call`** | `--metering per_call` | Exact $1.0$ unit per call regardless of response size |
| **`per_tool`** | `--metering per_tool` | Distinct fixed price (`--tool-prices`) or weight multiplier $w_{\text{tool}}$ (`--tool-multipliers`) per MCP tool / A2A skill |
| **`token_asymmetric`** | `--metering token_asymmetric` | Weighted input / output / cached tokens auto-extracted from OpenAI, Anthropic, vLLM & MCP `usage` dicts (with deterministic fallback) |
| **`cost_plus`** | `--metering cost_plus` | Upstream pass-through cost (`X-Upstream-Cost-Usd`, `X-Upstream-Cost-Wei`, JSON `cost_usd`, or built-in model rate table) $\times (1 + m)$ |
| **`outcome`** | `--metering outcome` | Success-only / SLA-conditional billing: full price iff HTTP 2xx $\land$ no JSON-RPC error $\land$ latency $\le L_{\text{sla}}$ $\land$ required keys present; otherwise $C_{\text{fail}}$ (default $0$) with signed receipt |
| **`legacy_output`** *(default)* | `--metering legacy_output` | 10-output-token blocks: $\max(1, \lfloor T_{\text{out}} / 10 \rfloor)$ |

### Asymmetric Token Weighting (`token_asymmetric`)

$$
u_{\text{billable}} = \frac{w_{\text{in}} \cdot (T_{\text{in}} - T_{\text{cached}}) + w_{\text{cached}} \cdot T_{\text{cached}} + w_{\text{out}} \cdot T_{\text{out}}}{T_{\text{unit}}}
$$

with defaults $w_{\text{in}} = 1.0$, $w_{\text{out}} = 4.0$, $w_{\text{cached}} = 0.25$, and $T_{\text{unit}} = 1000$.

### Upstream Cost Pass-Through + Margin (`cost_plus`)

$$
C_{\text{raw}} = \max\!\left(C_{\text{floor}},\; \operatorname{round}\!\left(C_{\text{upstream}} \cdot (1 + m) \cdot w_{\text{tool}}\right)\right), \qquad C_{\text{actual}} = \min\!\left(C_{\max},\; C_{\text{raw}}\right)
$$

### Success-Only / SLA-Conditional Billing (`outcome`)
Evaluated in [Technical Note #07](https://amortia.cloud/research/outcome-slashing.html) (0.34 µs inline check, 100% wasted fault spend eliminated across HTTP 503s, timeouts, and schema hallucinations; pairs with `StakeSlashingAdapter.sol`):

$$
C_{\text{actual}} =
\begin{cases}
\min(C_{\max},\; p_{\text{eff}}) & \text{if } \mathrm{HTTP} \in [200, 299] \;\land\; \neg \mathrm{error} \;\land\; \ell \le L_{\text{sla}} \;\land\; \mathcal{K}_{\text{req}} \subseteq \mathrm{result}, \\
\min(C_{\max},\; C_{\text{fail}}) & \text{otherwise (default } C_{\text{fail}} = 0\text{, signed receipt + }\texttt{X-Amortia-Outcome: SLA\_BREACH}\text{).}
\end{cases}
$$

### Composing Per-Tool, Asymmetric Tokens, Cost-Plus & Outcome SLA

```python
from amortia import wrap_asgi_app

# Example A: Per-tool fixed price schedule for heterogeneous MCP tools
app = wrap_asgi_app(
    my_mcp_app,
    pricing_mode="fixed",
    metering_mode="per_tool",
    initial_unit_price_wei=1_000,
    tool_fixed_prices={"search_docs": 500, "run_sql": 4_000, "deep_audit": 15_000},
)

# Example B: Tail-latency PID SLA controller + 4x output-weighted token billing
llm_app = wrap_asgi_app(
    my_rag_mcp_app,
    pricing_mode="latency_pid",
    target_latency_ms=250.0,
    metering_mode="token_asymmetric",
    input_token_weight=1.0,
    output_token_weight=4.0,
    cached_token_weight=0.25,
    tokens_per_unit=1000,
)

# Example C: Upstream LLM/API pass-through + 20% margin in USDC micro-units
wrapper_app = wrap_asgi_app(
    my_orchestrator_app,
    pricing_mode="fixed",
    metering_mode="cost_plus",
    cost_plus_margin=0.20,       # +20% markup on X-Upstream-Cost-Usd or model usage
    usd_to_wei_rate=1_000_000.0, # 6-decimal Base USDC micro-units
    cost_plus_floor_wei=500,     # $0.0005 minimum gateway floor
)

# Example D: Priority SLA lanes + success-only outcome billing (pairs with StakeSlashingAdapter)
sla_app = wrap_asgi_app(
    my_defi_auditor_app,
    pricing_mode="priority_lanes",
    priority_lanes="economy=0,standard=0.25,urgent=1.0",
    max_concurrent=4,
    metering_mode="outcome",
    outcome_deadline_ms=500.0,
    outcome_required_keys=["protocol", "risk_score"],
)
```

!!! note "Syntactic SLA vs. Semantic LLM Correctness"
    Inline `outcome` metering evaluates **deterministic transport, latency-deadline, and JSON-schema predicates** (`HTTP 200`, JSON-RPC `error == null`, `elapsed_ms <= outcome_deadline_ms`, and required top-level/result keys) in ~`0.34 µs` with zero LLM-as-a-judge overhead. It enforces **syntactic & operational SLAs**—not semantic factual truth of free-form LLM prose. Pair it with domain-specific structured schemas or downstream verification hooks when semantic validation is required.

---

## Client Spend Firewall & Urgency-Aware A2A Routing

`EconomicMCPClient` and `MultiProviderA2ARouter` enforce deterministic spend ceilings **locally before signing any `X-PAYMENT` voucher**:

- **Hard Session Budget (`budget_wei`):** Tracks cumulative spent units across all calls and raises `BudgetExceededError` before forwarding if $C_{\text{spent}} + C_{\max} > B_{\text{session}}$.
- **Per-Call Unit Cap (`max_units_per_call`):** Bounds maximum pre-authorized spend per single invocation so a price spike cannot drain a session in one call.
- **Retry-Storm Cutoff:** Dynamic price escalation plus local circuit breaking cuts runaway retry spend by **23.9×–31.2×**.
- **Urgency-Aware A2A Routing:** `MultiProviderA2ARouter` scores verified `x-econ` candidates by minimizing total utility cost:

$$
J_i(j) = c_j + \alpha_i \cdot \hat{\ell}_j + \gamma_i \cdot r_j
$$

sending urgent tasks (high $\alpha_i$) to low-latency tiers and background jobs to economy tiers with automatic HTTP `402` failover.
