"""Render-time policy tests for the graphguard-scoring Helm chart.

Needs the `helm` binary. In CI GRAPHGUARD_REQUIRE_HELM=1 turns a missing
binary into a failure instead of a skip, so these checks cannot silently vanish.
"""
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "infrastructure" / "helm" / "graphguard-scoring"
PIN = "ab" * 32

if shutil.which("helm") is None:
    if os.environ.get("GRAPHGUARD_REQUIRE_HELM") == "1":
        raise RuntimeError("helm is required for chart tests in CI")
    pytest.skip("helm not installed", allow_module_level=True)


def render(*sets: str, ok: bool = True):
    args = ["helm", "template", "gg", str(CHART), "--namespace", "graphguard"]
    for item in sets:
        args += ["--set", item]
    proc = subprocess.run(args, capture_output=True, text=True)
    if not ok:
        assert proc.returncode != 0, "render unexpectedly succeeded"
        return proc.stderr
    assert proc.returncode == 0, proc.stderr
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def by_kind(docs, kind):
    return [doc for doc in docs if doc["kind"] == kind]


def scoring_container(docs):
    (deployment,) = by_kind(docs, "Deployment")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return deployment, container


def test_manifest_pin_is_mandatory_and_validated():
    assert "manifestSha256" in render(ok=False)
    assert "manifestSha256" in render("model.manifestSha256=not-a-sha", ok=False)
    assert "manifestSha256" in render(f"model.manifestSha256={PIN.upper()}", ok=False)


def test_short_inline_api_key_rejected():
    render(f"model.manifestSha256={PIN}", "auth.apiKey=short", ok=False)


def test_default_render_is_hardened():
    docs = render(f"model.manifestSha256={PIN}")
    deployment, container = scoring_container(docs)
    pod = deployment["spec"]["template"]["spec"]
    assert deployment["spec"]["replicas"] == 2
    assert deployment["spec"]["strategy"]["rollingUpdate"] == {"maxUnavailable": 0, "maxSurge": 1}
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    sc = container["securityContext"]
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]
    assert container["resources"]["limits"]["memory"] and container["resources"]["requests"]["cpu"]
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert probe in container
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert container["lifecycle"]["preStop"]["exec"]["command"][0] == "sleep"


def test_api_key_comes_from_secret_never_plain_env():
    docs = render(f"model.manifestSha256={PIN}")
    _, container = scoring_container(docs)
    env = {item["name"]: item for item in container["env"]}
    assert "value" not in env["GRAPHGUARD_API_KEY"]
    assert env["GRAPHGUARD_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "gg-graphguard-scoring-api-key"
    assert env["GRAPHGUARD_MODEL_MANIFEST_SHA256"]["value"] == PIN
    (secret,) = by_kind(docs, "Secret")
    assert secret["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


def test_existing_secret_skips_generated_secret():
    docs = render(f"model.manifestSha256={PIN}", "auth.existingSecret=my-key")
    assert by_kind(docs, "Secret") == []
    _, container = scoring_container(docs)
    env = {item["name"]: item for item in container["env"]}
    assert env["GRAPHGUARD_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "my-key"


def test_pdb_and_service_selectors_never_match_helm_test_pod():
    docs = render(f"model.manifestSha256={PIN}")
    (pdb,) = by_kind(docs, "PodDisruptionBudget")
    assert pdb["spec"]["minAvailable"] == 1
    (service,) = by_kind(docs, "Service")
    selector = service["spec"]["selector"]
    test_pods = [doc for doc in by_kind(docs, "Pod")
                 if doc["metadata"]["annotations"].get("helm.sh/hook") == "test"]
    assert len(test_pods) == 1
    labels = test_pods[0]["metadata"]["labels"]
    assert not all(labels.get(key) == value for key, value in selector.items())
    deployment, _ = scoring_container(docs)
    pod_labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert all(pod_labels.get(key) == value for key, value in selector.items())


def test_single_replica_has_no_pdb_and_nodeport_is_optional():
    docs = render(f"model.manifestSha256={PIN}", "replicaCount=1",
                  "service.type=NodePort", "service.nodePort=30080")
    assert by_kind(docs, "PodDisruptionBudget") == []
    (service,) = by_kind(docs, "Service")
    assert service["spec"]["ports"][0]["nodePort"] == 30080


def test_optional_hpa_and_network_policy():
    docs = render(f"model.manifestSha256={PIN}", "autoscaling.enabled=true", "networkPolicy.enabled=true")
    (hpa,) = by_kind(docs, "HorizontalPodAutoscaler")
    assert hpa["spec"]["minReplicas"] == 2
    deployment, _ = scoring_container(docs)
    assert "replicas" not in deployment["spec"]
    (policy,) = by_kind(docs, "NetworkPolicy")
    assert policy["spec"]["egress"] == []
    assert set(policy["spec"]["policyTypes"]) == {"Ingress", "Egress"}
