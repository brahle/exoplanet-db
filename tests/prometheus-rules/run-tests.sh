#!/usr/bin/env bash
# Offline `promtool test rules` for deploy/k8s/base/prometheus-rules.yaml (Nexus b835f743).
# The rules are extracted from the deployed manifest, never from a copy kept beside the test.
# Needs promtool (from a Prometheus release tarball; or set PROMTOOL) and python3 with PyYAML.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
src="${1:-$repo/deploy/k8s/base/prometheus-rules.yaml}"
promtool="${PROMTOOL:-promtool}"

command -v "$promtool" >/dev/null || { echo "FATAL: promtool not found; set PROMTOOL" >&2; exit 1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

python3 - "$src" "$tmp/rules.yaml" <<'PY'
import sys, yaml
docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d and d.get("kind") == "PrometheusRule"]
assert len(docs) == 1, f"expected one PrometheusRule, found {len(docs)}"
yaml.safe_dump({"groups": docs[0]["spec"]["groups"]}, open(sys.argv[2], "w"), sort_keys=False)
PY
cp "$here/test.yaml" "$tmp/test.yaml"

"$promtool" check rules "$tmp/rules.yaml"
cd "$tmp" && "$promtool" test rules test.yaml
