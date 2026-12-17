---
description: "Browse all 12 published Amortia empirical technical notes (TN-01 to TN-12) covering retry-storm cutoffs, TCP/GPU latency, SIGKILL chaos, and L2 gas amortization."
math: true
---

# Research & Empirical Benchmarks

All reproducible benchmark harnesses, pinned result datasets, and LaTeX paper sources live in our public **[`amortia/amortia-research`](https://github.com/amortia/amortia-research)** repository (Apache-2.0 code / CC BY 4.0 papers), keeping the core `amortia` runtime lean and dependency-light. All 12 standalone HTML technical notes and downloadable LaTeX PDFs are freely readable below.

Browse the full visual showcase on **[amortia.cloud/research.html](https://amortia.cloud/research.html)**.

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/amortia/amortia/blob/main/notebooks/amortia_live_vllm_benchmark.ipynb) **1-Click Reproducible Live GPU Benchmark (TN-11):** Run real NVIDIA CUDA `vLLM` + live `amortia-proxy` across all pricing engines (`fifo`, `eip1559`, `latency_pid`, `priority_lanes`, `amm`) + streaming SSE `token_asymmetric` metering directly on Google Colab (L4 / A100).

---

## Published Technical Notes *(HTML & PDF)*

| Study | Scope & Dataset | Measured Outcome | Status |
| :--- | :--- | :--- | :--- |
| **TN-01 · L2 Batch Gas Amortization** | Live Base Sepolia (`EscrowBatchSettlement.sol`, ETH & USDC) | **$1{,}130.4\times$ gas cut** ($78.85$ L2 gas/call at $7{,}500$ calls/tx; $\$2.93$/1M calls); $\mathcal{O}(1)$ claims ($37{,}478$ gas) | [Read HTML](https://amortia.cloud/research/l2-gas-amortization.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-l2-gas-amortization.pdf) |
| **TN-02 · Causal Guarded-DP Optimal Stopping** | $57{,}600$ real Base Mainnet blocks (`eth_feeHistory`, L2 execution gas excl. L1 DA) | **$+6.14\%$** Burst · **$+8.14\%$** Surge (+24.1 pp) · **$+13.39\%$** Shift (vs. $-15.94\%$ naive online DP) | [Read HTML](https://amortia.cloud/research/guarded-dp-stopping.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-guarded-dp-stopping.pdf) |
| **TN-03 · LLM Retry-Storm Containment** | 7 live Apple Silicon `vllm-metal` models (`1.5B`–`14.8B`, 4 families) | **$23.9\times$–$31.2\times$** spend cut · **$\sim 9\text{ ms}$** median 0-RTT (**$0.47\%$** @ 14.8B) · **$100\%$** urgency routing | [Read HTML](https://amortia.cloud/research/llm-retry-containment.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-llm-retry-containment.pdf) |
| **TN-04 · Stablecoin Denomination & Depeg Risk** | $276{,}937$ live Uniswap V2 `Sync` events across 4 crises | **USDC $20.9\times$ safer** ($-4.73\%$ SVB worst haircut vs. $-98.93\%$ `WLUNA/WETH`; $94.69\%$ eff.) | [Read HTML](https://amortia.cloud/research/usdc-depeg-solvency.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-usdc-depeg-solvency.pdf) |
| **TN-05 · Tail-Latency PID vs. Call-Count EIP-1559** | Simulated 10-seed $G/G/8$ GPU heavy-tailed reasoning benchmark (unified 42 req/s baseline) | **$88.9\%$–$90.4\%$** urgent SLA goodput · **$0.70\text{ s}$** wave p95 ($21.6\times$ lower) · **#1 SLA welfare** in all 3 regimes | [Read HTML](https://amortia.cloud/research/latency-pid-vs-eip1559.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-latency-pid-vs-eip1559.pdf) |
| **TN-06 · Priority SLA Lanes & Tip-Spread Equilibrium** | Simulated 10-seed $G/G/8$ sweep ($\rho \le 1.35$), Wardrop IC, & live `asyncio` `AsyncPriorityGate` | **$190.5\text{ ms}$** urgent p95 (**$99.8\%$** sim. SLA) @ 135% load · **$65.1\% \to 0.7\%$** starvation cut · **$9.50\times$** live speedup ($0.71\,\mu\text{s}$/op) | [Read HTML](https://amortia.cloud/research/priority-lanes-isolation.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-priority-lanes-isolation.pdf) |
| **TN-07 · Outcome Billing & Optimistic Schema Slashing** | 800 live signed ASGI fault-injection calls + Foundry Solc 0.8.26 (`StakeSlashingAdapter.sol`) | **$100\%$** 0-wei fault protection (**$0.34\,\mu\text{s}$**) · **$356\times$–$3{,}563\times$** L2 gas cut · **$3.71\times$** refute defense | [Read HTML](https://amortia.cloud/research/outcome-slashing.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-outcome-slashing.pdf) |
| **TN-08 · Base Mainnet USDC & Smart-Wallet Signers** | Foundry Solc 0.8.26 (56 EVM gas runs: EOA, 1-of-1, Session-Key, 2-of-3 Safe, GasBomb DoS) | **$+\$0.10$–$\$0.45$/1M** ERC-1271 premium · **$+\$0.0011$** gasless 4337 · **$49/49$** DoS liveness | [Read HTML](https://amortia.cloud/research/usdc-smart-wallets.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-usdc-smart-wallets.pdf) |
| **TN-09 · Composable 6×6 Pricing & Metering Matrix** | Simulated 10-seed $G/G/8$ (6 engines + FIFO vs. Oracle, 4 regimes) + 10k live `MeteringSchedule` calls | **$84.5\%$** AMM macro welfare (**$95.3\%$** surge vs. $55.2\%$ FIFO) · **$94$–$100\%$** Priority SLA · **$R^2=1.00$** `cost_plus` · **$0\%$** `outcome` waste | [Read HTML](https://amortia.cloud/research/pricing-metering-matrix.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-pricing-metering-matrix.pdf) |
| **TN-10 · Live Multi-Process TCP/HTTP Sidecar Stress** | 3-process live OS TCP sockets ($C=1$–$100$ wallets, SQLite WAL, 20 SSE streams, `v0.5.1` $\to$ `v0.5.2`) | **$0.98\text{ ms}$** added p50 · **$1{,}275\text{ req/s}$** peak ($14.4\times$) · **$4{,}305\text{ rec/s}$** audit verify ($25.9\times$) · **$0.0000\%$** live AMM error | [Read HTML](https://amortia.cloud/research/live-http-sidecar.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-live-http-sidecar.pdf) |
| **TN-11 · Live NVIDIA L4 CUDA `vLLM` Validation** | Live NVIDIA L4 (`Qwen2.5-14B-AWQ`, $C=32$, 7 live runs + 12 SSE streams, `v0.5.2` $\to$ `v0.5.3`) | **$1.61$–$1.89\text{ ms}$** (**$0.014\%$–$0.034\%$** of `vLLM`) · **$75.8\%$** Priority SLA · **Prop. 2** verified live (**$+60.6\text{ pp}$** SLA, **$-40\%$** lat) · **$506/506$** audit | [Read HTML](https://amortia.cloud/research/live-vllm-gpu.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-live-vllm-gpu.pdf) |
| **TN-12 · Live 3-Replica Scaling & `SIGKILL` Chaos** | 3 live `amortia-proxy` pods on real Valkey 8, PostgreSQL 16 & RustFS S3 Object Lock (WORM) | **$2.51\text{ ms}$** p50 / **$1{,}060\text{ req/s}$** · **$10/10$** single-winner races (**$0$** dbl-spends) · **$0.0$** leaked slots after `kill -9` · **$600/600$** WORM Parquet (**$2{,}370\text{ rec/s}$**) | [Read HTML](https://amortia.cloud/research/multireplica-chaos.html) · [PDF Paper](https://amortia.cloud/research/papers/amortia-multireplica-chaos.pdf) |

---

## Collaborations & Preprints

For early review copies, reproducible benchmark collaboration, or running the evaluation harness against your own MCP/A2A agent fleet, contact **[julius.landes@amortia.cloud](mailto:julius.landes@amortia.cloud)**.
