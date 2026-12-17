---
description: "Enable optional Base L2 ETH and Circle USDC batch settlement using EscrowBatchSettlement.sol v2 and the autonomous Guarded-DP amortia-settler daemon."
math: true
---

# Layer-2 Batch Settlement & `amortia-settler`

Settling individual sub-cent agent calls directly on-chain does not scale. Amortia keeps all per-call execution off-chain in **cumulative EIP-712 payment channels** and amortizes settlement into periodic Base Layer-2 batch transactions.

---

## Cumulative Payment Channels

For each `(client, provider, channelId)` tuple, the client signs monotonically increasing `cumulativeAuthorized` vouchers off-chain:

- Call 1: `cumulativeAuthorized = 100`, `nonce = 1`
- Call 2: `cumulativeAuthorized = 225`, `nonce = 2`
- Call 100: `cumulativeAuthorized = 14,800`, `nonce = 100`

Because each new voucher supersedes all earlier nonces on that channel, `amortia-proxy` only needs to store and submit **one latest voucher per active client channel** when calling `POST /admin/settle`.

- **Measured L2 compression:** **1,130x** L2 execution-gas compression (**78.8 L2 gas/call** batched across multi-channel Base Sepolia settlement; L1 calldata/blob DA is accounted separately).
- **Pull-Over-Push Accounting:** `settleBatch()` and `settleBatchToken()` never push ETH or ERC-20 transfers inside the loop. They credit `providerBalance[provider]` / `tokenProviderBalance[token][provider]` in storage, eliminating DoS/griefing vectors. Providers withdraw accrued revenue in $\mathcal{O}(1)$ gas via `claimAllRevenue()` (37,478 gas) or `claimAllTokenRevenue(token)`.

### Pre-Authorization Headroom & Kill-Switch Settlement Semantics

- **Final-Call Headroom Reconciliation:** Before each call, the client signs `cumulativeAuthorized = prior_metered + maxCallCost`. When `POST /admin/settle` calls `settleBatch(vouchers, actualTotals, sigs)` or `settleBatchToken(...)`, the contract requires `actualTotal <= v.cumulativeAuthorized` and debits **only `actualTotal = cumulative_metered_wei`** (the exact sum of signed post-call receipts), never the unused `maxCallCost` headroom on the final call.
- **Kill-Switch & Revocation Window:** Triggering a client-side budget cutoff or cloud kill-switch immediately halts *new* voucher signing and blocks future proxy calls, but **any already-signed, unexpired EIP-712 voucher remains settleable on-chain until `v.expiry`** (up to its signed `cumulativeAuthorized` cap). For tight blast-radius containment in production, configure short voucher TTLs (`quote_ttl_seconds`, e.g., `60–300s`) and conservative `max_units_per_call` / `maxCallCost` ceilings.

---

## Native ETH, ERC-20 USDC & ERC-1271 Smart Wallets (`v0.5.0`)

`EscrowBatchSettlement.sol` supports two parallel settlement rails in a single audited contract, accepting both EOA (`ecrecover`) and **ERC-1271 smart-contract wallet** signers (Coinbase Smart Wallet, Safe 2-of-3 multisigs, and session-key accounts):

| Rail | Voucher Type | Escrow Functions | Batch Settlement (Strict / Fault-Isolated) | Provider Claim |
| :--- | :--- | :--- | :--- | :--- |
| **Native ETH** | `CumulativeVoucher` | `deposit()`, `depositFor(beneficiary)`, `withdraw(amount)` | `settleBatch(...)` / `settleBatchSafe(...)` | `claimAllRevenue()` |
| **ERC-20 USDC** | `TokenCumulativeVoucher` | `depositToken(token, amount)`, `depositTokenFor(token, beneficiary, amount)`, `withdrawToken(token, amount)` | `settleBatchToken(...)` / `settleBatchTokenSafe(...)` | `claimAllTokenRevenue(token)` |

- **Gas-Bounded ERC-1271 Verification:** Smart-wallet `isValidSignature(digest, sig)` calls are strictly read-only (`staticcall`) and hard-capped at `ERC1271_GAS_STIPEND = 50_000` gas, preventing malicious `GasBombSmartWallet` signers from exhausting batch gas (see [TN-08](https://amortia.cloud/research/usdc-smart-wallets.html)).
- **Fault-Isolated Multi-Tenant Batches:** `settleBatchSafe()` and `settleBatchTokenSafe()` emit `VoucherSkipped(channelKey, client, reasonCode)` and continue on expired, stale, underfunded, or invalid/gas-bomb vouchers—protecting honest co-tenants from settlement DoS.
- **Sponsored / Paymaster Funding:** `depositTokenFor(token, beneficiary, amount)` and `depositFor(beneficiary)` let corporate treasuries or ERC-4337 Paymasters pre-fund agent smart-wallet escrow balances in a single transaction.

Enable USDC settlement on `amortia-proxy` via `AMORTIA_SETTLEMENT_TOKEN` (or `--settlement-token`):

```bash
# Base Mainnet Circle USDC
export AMORTIA_SETTLEMENT_TOKEN="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

# Base Sepolia Circle USDC
export AMORTIA_SETTLEMENT_TOKEN="0x036CbD53842c5426634e7929541eC2318f3dCF7e"
```

---

## Autonomous Settlement with `amortia-settler`

Instead of flushing on a blind fixed timer (which may settle right into an L2 base-fee spike), run **`amortia-settler`** (`amortia.proxy.settler`).

`amortia-settler` polls `/econ/status` alongside live Base L2 `baseFeePerGas` (`eth_getBlockByNumber("latest")`) and runs a strictly causal **Guarded L2 Optimal Stopping** policy (`GuardedL2StoppingPolicy`):

On each polling tick (`--interval-s`, default `120s`), `GuardedL2StoppingPolicy` evaluates four ordered gates:

1. **Balance check:** If $B_{\text{unsettled}} < B_{\min}$, observe gas $g_t$ and remain idle.
2. **Deadline & warmup:** Flush immediately if deferral age $a_t \ge H_{\max}$ or observed history $t < t_{\text{warmup}}$.
3. **Calm-regime CV gate & breakout guard:** Flush immediately if trailing volatility $\mathrm{CV}_t < 0.12$ (flat fee regime), or if the OOD quantile ceiling or upward Page-CUSUM fires:

$$
\mathrm{CV}_t = \frac{\sigma_t}{\mu_t} < 0.12 \quad \lor \quad g_t > 1.25\,Q_{0.95}(g_{t-W:t-1}) \quad \lor \quad S_t = \max\!\left(0,\; S_{t-1} + z_t - k\right) \ge h
$$

4. **Markov Bellman reservation threshold:** Estimate a Laplace-smoothed empirical transition matrix $\hat{P}$ over gas quantiles and solve the finite-horizon Bellman recursion for remaining horizon $\tau = H_{\max} - a_t$:

$$
V_\tau(s) = \min\!\left(c(s),\; \lambda \bar{g} + \sum_{s'} \hat{P}(s' \mid s)\, V_{\tau - 1}(s')\right), \qquad \text{settle iff } g_t \le G^*(t)
$$

### Policy Safeguards

1. **Flat-Fee Volatility Gate ($\mathrm{CV}_t < 0.12$):** During calm Base L2 periods where fees are flat, settles immediately with zero unnecessary deferral delay.
2. **OOD Upper-Quantile & Page-CUSUM Guard:** Detects sustained upward L2 gas regime shifts ($g_t > 1.25\,Q_{0.95}$ or $S_t \ge 4.0$) and flushes early to prevent breakout tail regret.
3. **Expanding-Window Markov Bellman DP:** Computes the finite-horizon reservation price $G^*(t)$ strictly causally over observed L2 gas quantiles.
4. **Hard Deadline (`--max-defer-epochs`):** Guarantees settlement always flushes within a bounded window (default: $H_{\max} = 12$ epochs).

### Running `amortia-settler`

```bash
# Continuous background daemon (polls every 120s)
amortia-settler \
  --proxy-url http://127.0.0.1:8080 \
  --rpc-url https://sepolia.base.org \
  --min-unsettled-wei 100000000000000 \
  --max-defer-epochs 12 \
  --interval-s 120

# Single evaluation pass (for Kubernetes CronJobs or CI dry runs)
amortia-settler --proxy-url http://amortia-proxy:8080 --rpc-url https://sepolia.base.org --once --dry-run
```
