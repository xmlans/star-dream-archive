export type ExecutorPreference =
  | "prefer_nodes"
  | "prefer_k8s"
  | "k8s_only"
  | "nodes_only";

export interface StorageSettings {
  highWatermarkPercent: number;
  nominalUnlimitedBytes: number;
  replicaCount: number | "all";
  healthIntervalMinutes: number;
  quickCheckCron: string;
  deepCheckNewUploads: boolean;
  deepCheckMaxMBps: number;
  deleteSourceAfterDays: number;
  maxUploadBytes: number;
}

export interface SecuritySettings {
  privateEndpointAllowlist: string[];
  storageEndpointAllowlist: string[];
  requireHttpsForAgents: boolean;
}

export interface SchedulerSettings {
  globalMaxConcurrent: number;
  executorPreference: ExecutorPreference;
  k8sExecutorEnabled: boolean;
  k8sMaxConcurrent: number;
  leaseSeconds: number;
  heartbeatSeconds: number;
  offlineAfterSeconds: number;
  offlineGraceSeconds: number;
  pausedOfflineGraceSeconds: number;
  maxAttempts: number;
  retryBackoffSeconds: number;
  dispatchPaused: boolean;
}

export interface CrawlerResourceSettings {
  defaultBrowserWindows: number;
  agentCpuPerBrowser: number;
  agentMemPerBrowser: number;
  minFreeDisk: number;
  k8sCrawlerCpu: string | null;
  k8sCrawlerMemory: string | null;
}

export interface SystemSettingsOut {
  storage: StorageSettings;
  security: SecuritySettings;
  scheduler: SchedulerSettings;
  crawlerResources: CrawlerResourceSettings;
}

export type SystemSettingsUpdateIn = SystemSettingsOut;

const GIB = 1024 ** 3;
const TIB = 1024 ** 4;

export const EXECUTOR_PREFERENCES: readonly ExecutorPreference[] = [
  "prefer_nodes",
  "prefer_k8s",
  "k8s_only",
  "nodes_only",
];

export const DEFAULT_SYSTEM_SETTINGS: SystemSettingsOut = {
  storage: {
    highWatermarkPercent: 90,
    nominalUnlimitedBytes: TIB,
    replicaCount: 0,
    healthIntervalMinutes: 5,
    quickCheckCron: "0 3 * * 0",
    deepCheckNewUploads: true,
    deepCheckMaxMBps: 20,
    deleteSourceAfterDays: 7,
    maxUploadBytes: 50 * GIB,
  },
  security: {
    privateEndpointAllowlist: [],
    storageEndpointAllowlist: [],
    requireHttpsForAgents: true,
  },
  scheduler: {
    globalMaxConcurrent: 0,
    executorPreference: "prefer_nodes",
    k8sExecutorEnabled: true,
    k8sMaxConcurrent: 0,
    leaseSeconds: 60,
    heartbeatSeconds: 15,
    offlineAfterSeconds: 45,
    offlineGraceSeconds: 300,
    pausedOfflineGraceSeconds: 86400,
    maxAttempts: 3,
    retryBackoffSeconds: 60,
    dispatchPaused: false,
  },
  crawlerResources: {
    defaultBrowserWindows: 2,
    agentCpuPerBrowser: 0.5,
    agentMemPerBrowser: 1 * GIB,
    minFreeDisk: 10 * GIB,
    k8sCrawlerCpu: null,
    k8sCrawlerMemory: null,
  },
};

function normalizeAllowlistEntries(entries: readonly string[]): string[] {
  const seen = new Set<string>();
  const normalized: string[] = [];
  for (const entry of entries) {
    if (typeof entry !== "string") {
      continue;
    }
    const clean = entry.trim().toLowerCase();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      normalized.push(clean);
    }
  }
  return normalized;
}

export function parseAllowlistText(raw: string): string[] {
  if (typeof raw !== "string") {
    return [];
  }
  return normalizeAllowlistEntries(raw.split(/[\n,]+/));
}

export function formatAllowlistText(entries: readonly string[]): string {
  if (!Array.isArray(entries)) {
    return "";
  }
  return normalizeAllowlistEntries(entries).join("\n");
}

function isSafeIntInRange(value: number, min: number, max?: number): boolean {
  return (
    typeof value === "number" &&
    Number.isFinite(value) &&
    Number.isSafeInteger(value) &&
    value >= min &&
    (max === undefined || value <= max)
  );
}

function isPositiveFiniteNumber(value: number): boolean {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function normalizeOptionalString(value: string | null | undefined): string | null {
  if (typeof value !== "string") {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function validateSystemSettingsForm(form: SystemSettingsOut): string[] {
  const errors: string[] = [];
  const { storage, scheduler, crawlerResources } = form;

  if (!isSafeIntInRange(storage.highWatermarkPercent, 50, 100)) {
    errors.push("storage_invalid_high_watermark");
  }
  if (!isSafeIntInRange(storage.nominalUnlimitedBytes, 1)) {
    errors.push("storage_invalid_nominal_unlimited");
  }
  if (
    storage.replicaCount !== "all" &&
    !isSafeIntInRange(storage.replicaCount, 0)
  ) {
    errors.push("storage_invalid_replica_count");
  }
  if (!isSafeIntInRange(storage.healthIntervalMinutes, 1, 1440)) {
    errors.push("storage_invalid_health_interval");
  }
  if (
    typeof storage.quickCheckCron !== "string" ||
    !storage.quickCheckCron.trim()
  ) {
    errors.push("storage_invalid_quick_check_cron");
  }
  if (!isSafeIntInRange(storage.deepCheckMaxMBps, 1)) {
    errors.push("storage_invalid_deep_check_max_mbps");
  }
  if (!isSafeIntInRange(storage.deleteSourceAfterDays, 0)) {
    errors.push("storage_invalid_delete_source_days");
  }
  if (!isSafeIntInRange(storage.maxUploadBytes, 1)) {
    errors.push("storage_invalid_max_upload_bytes");
  }

  if (!isSafeIntInRange(scheduler.globalMaxConcurrent, 0)) {
    errors.push("scheduler_invalid_global_max_concurrent");
  }
  if (!EXECUTOR_PREFERENCES.includes(scheduler.executorPreference)) {
    errors.push("scheduler_invalid_executor_preference");
  }
  if (!isSafeIntInRange(scheduler.k8sMaxConcurrent, 0)) {
    errors.push("scheduler_invalid_k8s_max_concurrent");
  }
  if (!isSafeIntInRange(scheduler.leaseSeconds, 5)) {
    errors.push("scheduler_invalid_lease_seconds");
  }
  if (!isSafeIntInRange(scheduler.heartbeatSeconds, 1)) {
    errors.push("scheduler_invalid_heartbeat_seconds");
  }
  if (!isSafeIntInRange(scheduler.offlineAfterSeconds, 5)) {
    errors.push("scheduler_invalid_offline_after_seconds");
  }
  if (!isSafeIntInRange(scheduler.offlineGraceSeconds, 0)) {
    errors.push("scheduler_invalid_offline_grace_seconds");
  }
  if (!isSafeIntInRange(scheduler.pausedOfflineGraceSeconds, 0)) {
    errors.push("scheduler_invalid_paused_offline_grace_seconds");
  }
  if (!isSafeIntInRange(scheduler.maxAttempts, 1)) {
    errors.push("scheduler_invalid_max_attempts");
  }
  if (!isSafeIntInRange(scheduler.retryBackoffSeconds, 0)) {
    errors.push("scheduler_invalid_retry_backoff_seconds");
  }

  if (!isSafeIntInRange(crawlerResources.defaultBrowserWindows, 1)) {
    errors.push("crawler_invalid_browser_windows");
  }
  if (!isPositiveFiniteNumber(crawlerResources.agentCpuPerBrowser)) {
    errors.push("crawler_invalid_agent_cpu");
  }
  if (!isSafeIntInRange(crawlerResources.agentMemPerBrowser, 1)) {
    errors.push("crawler_invalid_agent_mem");
  }
  if (!isSafeIntInRange(crawlerResources.minFreeDisk, 0)) {
    errors.push("crawler_invalid_min_free_disk");
  }

  return errors;
}

export function buildSystemSettingsUpdate(
  form: SystemSettingsOut,
): SystemSettingsUpdateIn {
  const errors = validateSystemSettingsForm(form);
  if (errors.length > 0) {
    throw new Error(errors[0]);
  }

  return {
    storage: {
      highWatermarkPercent: form.storage.highWatermarkPercent,
      nominalUnlimitedBytes: form.storage.nominalUnlimitedBytes,
      replicaCount: form.storage.replicaCount,
      healthIntervalMinutes: form.storage.healthIntervalMinutes,
      quickCheckCron: form.storage.quickCheckCron.trim(),
      deepCheckNewUploads: Boolean(form.storage.deepCheckNewUploads),
      deepCheckMaxMBps: form.storage.deepCheckMaxMBps,
      deleteSourceAfterDays: form.storage.deleteSourceAfterDays,
      maxUploadBytes: form.storage.maxUploadBytes,
    },
    security: {
      privateEndpointAllowlist: normalizeAllowlistEntries(
        form.security.privateEndpointAllowlist,
      ),
      storageEndpointAllowlist: normalizeAllowlistEntries(
        form.security.storageEndpointAllowlist,
      ),
      requireHttpsForAgents: Boolean(form.security.requireHttpsForAgents),
    },
    scheduler: {
      globalMaxConcurrent: form.scheduler.globalMaxConcurrent,
      executorPreference: form.scheduler.executorPreference,
      k8sExecutorEnabled: Boolean(form.scheduler.k8sExecutorEnabled),
      k8sMaxConcurrent: form.scheduler.k8sMaxConcurrent,
      leaseSeconds: form.scheduler.leaseSeconds,
      heartbeatSeconds: form.scheduler.heartbeatSeconds,
      offlineAfterSeconds: form.scheduler.offlineAfterSeconds,
      offlineGraceSeconds: form.scheduler.offlineGraceSeconds,
      pausedOfflineGraceSeconds: form.scheduler.pausedOfflineGraceSeconds,
      maxAttempts: form.scheduler.maxAttempts,
      retryBackoffSeconds: form.scheduler.retryBackoffSeconds,
      dispatchPaused: Boolean(form.scheduler.dispatchPaused),
    },
    crawlerResources: {
      defaultBrowserWindows: form.crawlerResources.defaultBrowserWindows,
      agentCpuPerBrowser: form.crawlerResources.agentCpuPerBrowser,
      agentMemPerBrowser: form.crawlerResources.agentMemPerBrowser,
      minFreeDisk: form.crawlerResources.minFreeDisk,
      k8sCrawlerCpu: normalizeOptionalString(
        form.crawlerResources.k8sCrawlerCpu,
      ),
      k8sCrawlerMemory: normalizeOptionalString(
        form.crawlerResources.k8sCrawlerMemory,
      ),
    },
  };
}
