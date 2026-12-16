# `amortia-proxy` Helm Chart

Production Kubernetes chart for **`ghcr.io/amortia/amortia/amortia-proxy`**, supporting two deployment topologies:

1. **Standalone Reverse-Proxy Gateway (default):** Points `amortia-proxy` at an existing internal MCP/A2A Kubernetes `Service` (`econ.target`). Zero changes to your existing Deployment.
2. **Co-Located Pod Sidecar (`upstreamSidecar.enabled=true`):** Runs your unmodified MCP/A2A container and `amortia-proxy` inside the same Pod over `http://127.0.0.1:<port>`, ensuring the upstream container is never exposed outside the Pod.

---

## Quickstart

### 1. Standalone Gateway (Wrap an Existing Internal Service)

```bash
kubectl create secret generic amortia-proxy-secret \
  --from-literal=provider-key="0x<YOUR_PROVIDER_PRIVATE_KEY>"

helm upgrade --install my-mcp-econ charts/amortia-proxy \
  --set econ.target=http://my-mcp-server.default.svc.cluster.local:8000 \
  --set econ.network=base-sepolia \
  --set econ.pricing=eip1559 \
  --set secret.existingSecret=amortia-proxy-secret
```

### 2. Production Base Sepolia Pod Sidecar + Scheduled L2 Settlement + HPA

```bash
helm upgrade --install my-mcp-econ charts/amortia-proxy \
  -f charts/amortia-proxy/values-base-sepolia.yaml \
  --set upstreamSidecar.image.repository=ghcr.io/your-org/your-mcp-server \
  --set upstreamSidecar.image.tag=v1.0.0
```

### 3. Enterprise Zero-Crypto Budget Firewall (Offline / `anvil` Mode)

```bash
helm upgrade --install corp-mcp-guard charts/amortia-proxy \
  -f charts/amortia-proxy/values-enterprise-firewall.yaml \
  --set econ.target=http://warehouse-mcp.data.svc.cluster.local:8000
```

### 4. Private GHCR Testing (Before Flipping Package Public)

```bash
kubectl create secret docker-registry ghcr-pull \
  --docker-server=ghcr.io \
  --docker-username=<GITHUB_USER> \
  --docker-password="<GITHUB_PAT_WITH_READ_PACKAGES>"

helm upgrade --install my-mcp-econ charts/amortia-proxy \
  --set 'imagePullSecrets[0].name=ghcr-pull'
```

### 5. Installing from GHCR OCI Registry (Tagged Releases)

Once a release tag (`v*`) is pushed and the package is public:
```bash
helm upgrade --install my-mcp-amortia oci://ghcr.io/amortia/amortia/charts/amortia-proxy --version 0.6.0
```

---

## Key Values Reference

| Parameter | Default | Description |
| :--- | :--- | :--- |
| `image.repository` / `image.tag` | `ghcr.io/amortia/amortia/amortia-proxy` / `0.6.0` | Sidecar container image (includes `/.well-known/did.json` & `agent_did`) |
| `econ.target` | `http://my-mcp-server:8000` | Upstream MCP/A2A URL (auto-overridden to `127.0.0.1` when `upstreamSidecar.enabled=true`) |
| `econ.network` | `base-sepolia` | Network preset (`base-sepolia` or `anvil`) |
| `econ.pricing` | `eip1559` | Dynamic pricing engine (`eip1559` or `amm`) |
| `econ.baseFeeWei` | `100000000000000` | Initial unit price in wei |
| `econ.maxCapacity` / `econ.epochCalls` | `8.0` / `4` | EIP-1559 / AMM capacity and epoch window |
| `secret.existingSecret` | `""` | Pre-existing K8s Secret containing `provider-key` |
| `upstreamSidecar.enabled` | `false` | Run unmodified MCP/A2A container inside the same Pod |
| `settlementCronJob.enabled` | `false` | Deploy a `CronJob` calling `POST /admin/settle` on schedule |
| `autoscaling.enabled` | `false` | Enable `HorizontalPodAutoscaler` (`autoscaling/v2`) |
| `podDisruptionBudget.enabled` | `false` | Enable `PodDisruptionBudget` |
| `ingress.enabled` | `false` | Enable Kubernetes `Ingress` (block `/admin/settle` externally!) |
| `observability.logFormat` | `json` | Structured audit log format (`json` or `text`) |
| `observability.mlflowTrackingUri` | `""` | MLflow 3.6+ server URI for native OTLP trace export (`/v1/traces`) |
| `observability.mlflowExperiment` | `amortia-proxy` | MLflow experiment name for trace grouping |
| `observability.otlpEndpoint` | `""` | Optional OTLP/HTTP endpoint override (Grafana/Jaeger/Datadog) |

## Local Validation (`helm lint` & `helm template`)

```bash
helm lint --strict charts/amortia-proxy
helm template demo charts/amortia-proxy -f charts/amortia-proxy/values-base-sepolia.yaml
helm template corp charts/amortia-proxy -f charts/amortia-proxy/values-enterprise-firewall.yaml
```
