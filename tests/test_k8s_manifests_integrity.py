from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_all_yaml_manifests_parse_cleanly() -> None:
    yaml_files = [
        *ROOT.glob("config/**/*.yaml"),
        *ROOT.glob("infra/**/*.yaml"),
        *ROOT.glob("observability/**/*.yaml"),
        *ROOT.glob("observability/**/*.yml"),
        *ROOT.glob("services/**/*.yml"),
        ROOT / "docker-compose.yml",
    ]
    assert len(yaml_files) >= 12
    for path in yaml_files:
        docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        assert docs and all(d is not None for d in docs), f"Empty YAML in {path}"


def test_karpenter_and_kserve_production_invariants() -> None:
    node_class = yaml.safe_load(
        (ROOT / "infra/karpenter/ec2nodeclass-gpu-bottlerocket.yaml").read_text(encoding="utf-8")
    )
    assert node_class["spec"]["amiFamily"] == "Bottlerocket"
    assert all(b["ebs"]["encrypted"] is True for b in node_class["spec"]["blockDeviceMappings"])

    node_pool = yaml.safe_load(
        (ROOT / "infra/karpenter/nodepool-gpu-spot.yaml").read_text(encoding="utf-8")
    )
    reqs = {r["key"]: r["values"] for r in node_pool["spec"]["template"]["spec"]["requirements"]}
    assert reqs["karpenter.sh/capacity-type"] == ["spot", "on-demand"]

    runtime = yaml.safe_load(
        (ROOT / "infra/kserve/servingruntime-vllm.yaml").read_text(encoding="utf-8")
    )
    args = runtime["spec"]["containers"][0]["args"]
    assert "--load-format=runai_streamer" in args
    assert "--enable-prefix-caching" in args
    assert any("--otlp-traces-endpoint=" in a for a in args)

    isvc = yaml.safe_load(
        (ROOT / "infra/kserve/inferenceservice-llama3-8b.yaml").read_text(encoding="utf-8")
    )
    assert isvc["metadata"]["annotations"]["serving.kserve.io/deploymentMode"] == "Standard"
    assert isvc["spec"]["predictor"]["minReplicas"] == 0

    dashboard = json.loads(
        (ROOT / "observability/grafana/dashboards/llmops-inference-dashboard.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(dashboard["panels"]) >= 5

    rbac_docs = list(
        yaml.safe_load_all(
            (ROOT / "infra/kserve/security-and-rbac.yaml").read_text(encoding="utf-8")
        )
    )
    assert any(
        d["kind"] == "ServiceAccount"
        and d["metadata"]["name"] == isvc["spec"]["predictor"]["serviceAccountName"]
        for d in rbac_docs
    )
    assert any(d["kind"] == "NetworkPolicy" for d in rbac_docs)

    k8s_apps = list(
        yaml.safe_load_all(
            (ROOT / "infra/helm/k8s-app-deployments.yaml").read_text(encoding="utf-8")
        )
    )
    assert any(d["kind"] == "Service" and d["metadata"]["name"] == "finops-redis" for d in k8s_apps)
    assert any(
        d["kind"] == "PodDisruptionBudget" and d["metadata"]["name"] == "ai-gateway-pdb"
        for d in k8s_apps
    )


def test_dockerfiles_copy_readme_and_run_non_root() -> None:
    dockerfiles = list((ROOT / "services").glob("*/Dockerfile"))
    assert len(dockerfiles) == 3
    for dockerfile in dockerfiles:
        text = dockerfile.read_text(encoding="utf-8")
        assert "README.md" in text, f"{dockerfile} must copy README.md for hatchling wheel build"
        assert "USER appuser" in text, f"{dockerfile} must run as non-root appuser"
        assert "HEALTHCHECK" in text, f"{dockerfile} should declare a HEALTHCHECK"
