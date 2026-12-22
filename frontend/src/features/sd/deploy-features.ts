export type DeployMode = "k8s" | "docker";

export interface SdFeatureFlags {
  deployMode: DeployMode;
  k8sExecutor: boolean;
  profileBrowser: boolean;
  qa: boolean;
  dedupe: boolean;
  crawlerProxies: boolean;
  liveWatch: boolean;
}

export type SdFeatureKey = keyof Omit<SdFeatureFlags, "deployMode">;

export function isDockerDeploy(features?: SdFeatureFlags | null): boolean {
  return features?.deployMode === "docker";
}

export function isFeatureEnabled(
  features: SdFeatureFlags | null | undefined,
  key: SdFeatureKey,
): boolean {
  if (!features) {
    return true;
  }
  const value = (features as Partial<Record<SdFeatureKey, boolean>>)[key];
  if (value === undefined) {
    return true;
  }

  return Boolean(value);
}

const FEATURE_NOTICES: Record<SdFeatureKey, string> = {
  k8sExecutor: "Kubernetes crawl execution requires Kubernetes deployment mode.",
  profileBrowser:
    "Interactive browser profile creation requires Kubernetes deployment mode.",
  qa: "Automated QA analysis requires Kubernetes deployment mode.",
  dedupe: "Deduplication index management requires Kubernetes deployment mode.",
  crawlerProxies:
    "Crawler proxy configuration requires Kubernetes deployment mode.",
  liveWatch: "Live watch requires Kubernetes deployment mode.",
};

export function unsupportedFeatureNotice(key: SdFeatureKey): string {
  return (
    (FEATURE_NOTICES as Partial<Record<SdFeatureKey, string>>)[key] ??
    "Requires Kubernetes deployment mode."
  );
}
