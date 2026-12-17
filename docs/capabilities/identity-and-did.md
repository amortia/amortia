---
description: "Verify AI agent counterparties with W3C did:erc8004 decentralized identity documents, /.well-known/did.json discovery, and on-chain ownership checks."
---

# W3C DID Identity (`did:erc8004`)

Amortia binds every proxied MCP server or A2A specialist agent to a **W3C DID Core v1.0** decentralized identifier anchored to an on-chain **ERC-8004 Identity Registry**, without requiring any changes to the upstream server.

---

## Canonical DID Format

```text
did:erc8004:<chain_id>:<registry_checksum_address>:<agent_id>
```

Example on Base Sepolia (`chainId 84532`):

```text
did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1
```

Every component is strictly validated by `parse_agent_did()` in `amortia.core.identity`:
- `chain_id`: positive integer EVM chain ID (`8453` Base Mainnet, `84532` Base Sepolia, `31337` Anvil).
- `registry_checksum_address`: EIP-55 checksummed ERC-8004 registry contract address.
- `agent_id`: positive integer registration ID owned by the provider's EVM signing key.

---

## Automatic `/.well-known/did.json` Serving

When `amortia-proxy` wraps an upstream server, it automatically serves a W3C DID Core v1.0 JSON-LD document at `GET /.well-known/did.json`:

```bash
curl -s http://localhost:8080/.well-known/did.json | python3 -m json.tool
```

```json
{
  "@context": [
    "https://www.w3.org/ns/did/v1",
    "https://w3id.org/security/suites/secp256k1recovery-2020/v2"
  ],
  "id": "did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1",
  "verificationMethod": [
    {
      "id": "did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1#controller-key",
      "type": "EcdsaSecp256k1RecoveryMethod2020",
      "controller": "did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1",
      "blockchainAccountId": "eip155:84532:0xYourProviderAddress"
    }
  ],
  "authentication": [
    "did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1#controller-key"
  ],
  "service": [
    {
      "id": "did:erc8004:84532:0x502D6EAB5820B347c5421e032b9E4bf62fD51Cca:1#agent-endpoint",
      "type": "A2AMCPService",
      "serviceEndpoint": "http://localhost:8080"
    }
  ]
}
```

---

## Non-Invasive A2A Agent Card Enrichment

For A2A specialist agents exposing `GET /.well-known/agent.json`, `amortia-proxy` proxies the upstream card and injects an `x-econ` metadata block automatically:

- `agent_did`: canonical `did:erc8004:...` identifier
- `provider`: provider EVM address (signer of receipts and SLA commitments)
- `pricing_mode`: `eip1559` or `amm`
- `unit_price_wei`: current dynamic unit price
- `settlement_contract` & `settlement_token`: Base L2 settlement target (`native` or ERC-20 USDC)
- `sla_contract`: optional `StakeSlashingAdapter` address

---

## Client-Side On-Chain Verification

`ERC8004IdentityResolver` queries the registry contract's `agents(uint256)` view function (`owner`, `agentCardUri`, `reputationScore`, `feedbackCount`) via JSON-RPC and verifies that the on-chain `owner` matches the provider address quoted in HTTP `402` responses and signing `X-PAYMENT-RESPONSE` receipts.

```python
from amortia.core.identity import ERC8004IdentityResolver
from amortia.router.router import MultiProviderA2ARouter

resolver = ERC8004IdentityResolver(rpc_url="https://sepolia.base.org")

router = MultiProviderA2ARouter(
    private_key="0x<CLIENT_PRIVATE_KEY>",
    provider_urls=["http://provider-fast:8080", "http://provider-economy:8080"],
    budget_wei=10**16,
    min_stake_wei=10**17,
    identity_resolver=resolver,
    require_verified_identity=True,  # Fail closed if DID owner != provider signer
)
```

!!! warning "Fail-Closed Mode"
    With `require_verified_identity=True` (or `--require-did` in `amortia-bridge`), any provider whose HTTP `402` quote or Agent Card lacks a valid `did:erc8004` owner binding is rejected with `IdentityVerificationError` before any voucher is signed.
