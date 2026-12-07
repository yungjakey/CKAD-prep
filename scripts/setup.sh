#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="${CKAD_CLUSTER_NAME:-ckad-prep}"
KUBE_CTX="kind-${CLUSTER_NAME}"
HTTP_PORT="${CKAD_HTTP_PORT:-8080}"
HTTPS_PORT="${CKAD_HTTPS_PORT:-8443}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# kind uses the harness kubeconfig; setup also refreshes its entries in the shared file.
export KUBECONFIG="${CKAD_KUBECONFIG:-$HOME/.kube/ckad-prep.yaml}"
mkdir -p "$(dirname "$KUBECONFIG")"

if [ "${KIND_EXPERIMENTAL_PROVIDER:-}" = "podman" ]; then
  RUNTIME="podman"
else
  RUNTIME="docker"
fi

log()  { printf "\033[1;32m==>\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33mWARN:\033[0m %s\n" "$*"; }
err()  { printf "\033[1;31mERR:\033[0m %s\n" "$*" >&2; }

CLUSTER_CFG=""
trap 'rm -f "$CLUSTER_CFG"' EXIT

# --- prereqs ---
for cmd in kind kubectl helm "$RUNTIME"; do
  command -v "$cmd" >/dev/null 2>&1 || { err "$cmd not found. Install it first."; exit 1; }
done

"$RUNTIME" info >/dev/null 2>&1 || {
  err "$RUNTIME is not running. Start it first (podman: podman machine start)."; exit 1; }

# --- cluster ---
if ! kind get clusters 2>/dev/null | grep -q "^${CLUSTER_NAME}$"; then
  CLUSTER_CFG="$(mktemp)"
  sed -e "s/__CKAD_HTTP_PORT__/${HTTP_PORT}/g" \
      -e "s/__CKAD_HTTPS_PORT__/${HTTPS_PORT}/g" \
      "${SCRIPT_DIR}/cluster.yaml" > "$CLUSTER_CFG"
  log "Creating kind cluster '${CLUSTER_NAME}'..."
  kind create cluster --config "$CLUSTER_CFG" --name "$CLUSTER_NAME" --wait 120s
else
  # an existing cluster: nodes stop with the machine (reboot, podman machine stop)
  # shellcheck disable=SC2046
  "$RUNTIME" start $(kind get nodes --name "$CLUSTER_NAME") >/dev/null
  kind export kubeconfig --name "$CLUSTER_NAME" >/dev/null
  log "Waiting for the API server..."
  for _ in $(seq 60); do kubectl --context "$KUBE_CTX" get --raw /readyz >/dev/null 2>&1 && break; sleep 2; done
fi

shared="${CKAD_SHARED_KUBECONFIG-$HOME/.kube/config}"
if [[ -n "$shared" ]]; then
  for path in clusters.server clusters.certificate-authority-data users.client-certificate-data users.client-key-data; do
    section=${path%%.*}
    field=${path#*.}
    value=$(kubectl --kubeconfig "$KUBECONFIG" config view --raw --minify --context "$KUBE_CTX" -o "jsonpath={.${section}[0].${section%s}.$field}")
    kubectl --kubeconfig "$shared" config set "$section.$KUBE_CTX.$field" "$value"
  done
  kubectl --kubeconfig "$shared" config set-context "$KUBE_CTX" --cluster "$KUBE_CTX" --user "$KUBE_CTX"
fi

# verify the pinned cluster context
kubectl cluster-info --context "$KUBE_CTX" >/dev/null 2>&1

log "Waiting for nodes to be ready..."
kubectl --context "$KUBE_CTX" wait --for=condition=Ready node --all --timeout=120s

# --- metrics-server (for kubectl top) ---
if kubectl --context "$KUBE_CTX" top nodes >/dev/null 2>&1; then
  log "Metrics-server already running."
else
  log "Installing metrics-server via helm..."
  helm --kube-context "$KUBE_CTX" repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ 2>/dev/null || true
  helm --kube-context "$KUBE_CTX" repo update metrics-server
  helm --kube-context "$KUBE_CTX" upgrade --install metrics-server metrics-server/metrics-server \
    --namespace kube-system \
    --set args='{--kubelet-insecure-tls}' \
    --wait
fi

# --- ingress-nginx (for ingress exercises) ---
if kubectl --context "$KUBE_CTX" get ns ingress-nginx >/dev/null 2>&1; then
  log "ingress-nginx already installed."
else
  log "Installing ingress-nginx via helm..."
  helm --kube-context "$KUBE_CTX" repo add ingress-nginx https://kubernetes.github.io/ingress-nginx 2>/dev/null || true
  helm --kube-context "$KUBE_CTX" repo update ingress-nginx
  helm --kube-context "$KUBE_CTX" upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
    --namespace ingress-nginx --create-namespace \
    --set controller.hostPort.enabled=true \
    --set controller.service.type=NodePort \
    --wait
fi

# --- helm repos for helm exercises ---
log "Adding common helm repos..."
helm --kube-context "$KUBE_CTX" repo add bitnami https://charts.bitnami.com/bitnami 2>/dev/null || true
helm --kube-context "$KUBE_CTX" repo update bitnami

# --- pre-pull images ---
log "Pre-pulling commonly used images..."
while IFS= read -r node; do
  [ -n "$node" ] || continue
  for img in nginx:latest busybox:latest busybox:1.28 perl:5.34; do
    if ! "$RUNTIME" exec "$node" crictl pull "$img" >/dev/null 2>&1; then
      warn "Failed to pull '$img' on node '$node'"
    fi
  done
done < <(kind get nodes --name "$CLUSTER_NAME" 2>/dev/null || true)

log "Setup complete. Cluster '${CLUSTER_NAME}' is ready."
log "Context: ${KUBE_CTX}"
kubectl --context "$KUBE_CTX" get nodes -o wide
