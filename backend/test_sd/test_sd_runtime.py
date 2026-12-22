"""Tests for deploy mode parsing and feature flags."""

import pytest

from btrixcloud.sd.runtime import DeployMode, get_deploy_mode, get_sd_features
from btrixcloud.storages import internal_frontend_origin


def test_default_is_k8s():
    assert get_deploy_mode({}) == DeployMode.K8S


@pytest.mark.parametrize("raw", ["docker", "DOCKER", " docker "])
def test_docker_parsed_case_insensitive(raw):
    assert get_deploy_mode({"DEPLOY_MODE": raw}) == DeployMode.DOCKER


def test_invalid_mode_raises():
    with pytest.raises(ValueError, match="DEPLOY_MODE"):
        get_deploy_mode({"DEPLOY_MODE": "swarm"})


def test_k8s_features_all_enabled():
    features = get_sd_features(DeployMode.K8S)
    assert features.deployMode == "k8s"
    assert features.k8sExecutor is True
    assert features.profileBrowser is True
    assert features.qa is True
    assert features.dedupe is True
    assert features.crawlerProxies is True
    assert features.liveWatch is True


def test_docker_features_k8s_only_disabled():
    features = get_sd_features(DeployMode.DOCKER)
    assert features.deployMode == "docker"
    assert not any(
        [
            features.k8sExecutor,
            features.profileBrowser,
            features.qa,
            features.crawlerProxies,
            features.liveWatch,
        ]
    )
    assert features.dedupe is True


def test_features_serialize_for_api():
    data = get_sd_features(DeployMode.DOCKER).model_dump(mode="json")
    assert data["deployMode"] == "docker"
    assert set(data) == {
        "deployMode",
        "k8sExecutor",
        "profileBrowser",
        "qa",
        "dedupe",
        "crawlerProxies",
        "liveWatch",
    }


def test_internal_frontend_origin_follows_deploy_mode(monkeypatch):
    for name in ("DEPLOY_MODE", "FRONTEND_ORIGIN", "DEFAULT_NAMESPACE"):
        monkeypatch.delenv(name, raising=False)
    assert internal_frontend_origin() == "http://browsertrix-cloud-frontend.default"
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    assert internal_frontend_origin() == "http://frontend"
    monkeypatch.setenv("FRONTEND_ORIGIN", "http://web:8080/")
    assert internal_frontend_origin() == "http://web:8080"
