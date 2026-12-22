"""Execution backends for scheduled crawl tasks."""

from .k8s import K8sExecutor

__all__ = ["K8sExecutor"]
