"""Deploy mode (k8s or docker) and the feature flags derived from it."""

import os
from collections.abc import Mapping
from enum import StrEnum

from pydantic import BaseModel


class DeployMode(StrEnum):
    """How the control plane is deployed."""

    K8S = "k8s"
    DOCKER = "docker"


def get_deploy_mode(env: Mapping[str, str] | None = None) -> DeployMode:
    """Read DEPLOY_MODE (default k8s). Raises ValueError on unknown values."""
    source = os.environ if env is None else env
    raw = source.get("DEPLOY_MODE", DeployMode.K8S.value).strip().lower()
    try:
        return DeployMode(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid DEPLOY_MODE {raw!r}: expected 'k8s' or 'docker'"
        ) from exc


class SdFeatures(BaseModel):
    """Features the frontend may offer in the current deploy mode.

    ``liveWatch`` here is the deployment-wide flag; crawls on external nodes
    never support live watching regardless of it.
    """

    deployMode: DeployMode
    k8sExecutor: bool
    profileBrowser: bool
    qa: bool
    dedupe: bool
    crawlerProxies: bool
    liveWatch: bool


def get_sd_features(mode: DeployMode) -> SdFeatures:
    """Feature flags for ``mode``. Everything that needs Kubernetes is off in docker.

    Dedupe uses kvrocks on Kubernetes and ``sd.dedupe`` in docker.
    """
    on_k8s = mode == DeployMode.K8S
    return SdFeatures(
        deployMode=mode,
        k8sExecutor=on_k8s,
        profileBrowser=on_k8s,
        qa=on_k8s,
        dedupe=True,
        crawlerProxies=on_k8s,
        liveWatch=on_k8s,
    )
