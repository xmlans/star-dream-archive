import { localized, msg } from "@lit/localize";
import type {
  SlInputEvent,
  SlSelectEvent,
  SlSwitch,
} from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import needLogin from "@/decorators/needLogin";
import {
  buildSystemSettingsUpdate,
  DEFAULT_SYSTEM_SETTINGS,
  formatAllowlistText,
  parseAllowlistText,
  validateSystemSettingsForm,
  type ExecutorPreference,
  type SystemSettingsOut,
} from "@/features/sd/settings-helpers";
import { formatStorageBytes } from "@/features/sd/storage-form";
import { isApiError } from "@/utils/api";

import "@/features/sd/admin-tabs";

interface SettingsDraftStrings {
  highWatermarkPercent: string;
  nominalUnlimitedBytes: string;
  replicaMode: "count" | "all";
  replicaCountValue: string;
  healthIntervalMinutes: string;
  quickCheckCron: string;
  deepCheckNewUploads: boolean;
  deepCheckMaxMBps: string;
  deleteSourceAfterDays: string;
  maxUploadBytes: string;

  privateEndpointAllowlistText: string;
  storageEndpointAllowlistText: string;
  requireHttpsForAgents: boolean;

  dispatchPaused: boolean;
  globalMaxConcurrent: string;
  executorPreference: ExecutorPreference;
  k8sExecutorEnabled: boolean;
  k8sMaxConcurrent: string;
  leaseSeconds: string;
  heartbeatSeconds: string;
  offlineAfterSeconds: string;
  offlineGraceSeconds: string;
  pausedOfflineGraceSeconds: string;
  maxAttempts: string;
  retryBackoffSeconds: string;

  defaultBrowserWindows: string;
  agentCpuPerBrowser: string;
  agentMemPerBrowser: string;
  minFreeDisk: string;
  k8sCrawlerCpu: string;
  k8sCrawlerMemory: string;
}

function toDraftStrings(s: SystemSettingsOut): SettingsDraftStrings {
  const isAllReplicas = s.storage.replicaCount === "all";
  return {
    highWatermarkPercent: String(s.storage.highWatermarkPercent),
    nominalUnlimitedBytes: String(s.storage.nominalUnlimitedBytes),
    replicaMode: isAllReplicas ? "all" : "count",
    replicaCountValue: isAllReplicas ? "0" : String(s.storage.replicaCount),
    healthIntervalMinutes: String(s.storage.healthIntervalMinutes),
    quickCheckCron: s.storage.quickCheckCron,
    deepCheckNewUploads: Boolean(s.storage.deepCheckNewUploads),
    deepCheckMaxMBps: String(s.storage.deepCheckMaxMBps),
    deleteSourceAfterDays: String(s.storage.deleteSourceAfterDays),
    maxUploadBytes: String(s.storage.maxUploadBytes),

    privateEndpointAllowlistText: formatAllowlistText(
      s.security.privateEndpointAllowlist,
    ),
    storageEndpointAllowlistText: formatAllowlistText(
      s.security.storageEndpointAllowlist,
    ),
    requireHttpsForAgents: Boolean(s.security.requireHttpsForAgents),

    dispatchPaused: Boolean(s.scheduler.dispatchPaused),
    globalMaxConcurrent: String(s.scheduler.globalMaxConcurrent),
    executorPreference: s.scheduler.executorPreference,
    k8sExecutorEnabled: Boolean(s.scheduler.k8sExecutorEnabled),
    k8sMaxConcurrent: String(s.scheduler.k8sMaxConcurrent),
    leaseSeconds: String(s.scheduler.leaseSeconds),
    heartbeatSeconds: String(s.scheduler.heartbeatSeconds),
    offlineAfterSeconds: String(s.scheduler.offlineAfterSeconds),
    offlineGraceSeconds: String(s.scheduler.offlineGraceSeconds),
    pausedOfflineGraceSeconds: String(s.scheduler.pausedOfflineGraceSeconds),
    maxAttempts: String(s.scheduler.maxAttempts),
    retryBackoffSeconds: String(s.scheduler.retryBackoffSeconds),

    defaultBrowserWindows: String(s.crawlerResources.defaultBrowserWindows),
    agentCpuPerBrowser: String(s.crawlerResources.agentCpuPerBrowser),
    agentMemPerBrowser: String(s.crawlerResources.agentMemPerBrowser),
    minFreeDisk: String(s.crawlerResources.minFreeDisk),
    k8sCrawlerCpu: s.crawlerResources.k8sCrawlerCpu ?? "",
    k8sCrawlerMemory: s.crawlerResources.k8sCrawlerMemory ?? "",
  };
}

function parseStrictNumber(raw: string): number {
  const trimmed = raw.trim();
  if (!trimmed) {
    return Number.NaN;
  }
  return Number(trimmed);
}

@customElement("btrix-sd-settings")
@localized()
@needLogin
export class SdSettingsPage extends BtrixElement {
  @state()
  private loadedSettings: SystemSettingsOut = DEFAULT_SYSTEM_SETTINGS;

  @state()
  private draft: SettingsDraftStrings = toDraftStrings(
    DEFAULT_SYSTEM_SETTINGS,
  );

  @state()
  private isLoading = false;

  @state()
  private hasLoaded = false;

  @state()
  private loadError: string | null = null;

  @state()
  private isSaving = false;

  @state()
  private saveError: string | null = null;

  @state()
  private saveSuccessMessage: string | null = null;

  private loadGeneration = 0;

  /** Until the first successful load the form holds defaults, and saving would
   * overwrite the real settings with them. */
  private get isFormLocked() {
    return this.isLoading || this.isSaving || !this.hasLoaded;
  }

  firstUpdated() {
    if (this.userInfo?.isSuperAdmin) {
      void this.fetchSettings();
    }
  }

  private async fetchSettings() {
    const gen = ++this.loadGeneration;
    this.isLoading = true;
    this.loadError = null;
    try {
      const data = await this.api.fetch<SystemSettingsOut>("/sd/settings");
      if (gen !== this.loadGeneration) {
        return;
      }
      this.loadedSettings = data;
      this.draft = toDraftStrings(data);
      this.hasLoaded = true;
    } catch (err) {
      if (gen !== this.loadGeneration) {
        return;
      }
      this.loadError = this.formatError(err);
    } finally {
      if (gen === this.loadGeneration) {
        this.isLoading = false;
      }
    }
  }

  private formatError(err: unknown): string {
    if (isApiError(err)) {
      if (typeof err.errorCode === "string") {
        return this.formatErrorCode(err.errorCode);
      }
      return err.message;
    }
    if (err instanceof Error) {
      return this.formatErrorCode(err.message);
    }
    return msg("An unexpected error occurred.");
  }

  private formatErrorCode(code: string): string {
    switch (code) {
      case "storage_invalid_high_watermark":
        return msg(
          "High watermark percent must be an integer between 50 and 100.",
        );
      case "storage_invalid_nominal_unlimited":
        return msg("Nominal unlimited bytes must be a positive integer.");
      case "storage_invalid_replica_count":
        return msg(
          "Replica count must be a non-negative integer or \"all\".",
        );
      case "storage_invalid_health_interval":
        return msg(
          "Health check interval must be an integer between 1 and 1440 minutes.",
        );
      case "storage_invalid_quick_check_cron":
        return msg("Quick verification cron expression is required.");
      case "storage_invalid_deep_check_max_mbps":
        return msg("Deep check rate limit must be an integer >= 1 MB/s.");
      case "storage_invalid_delete_source_days":
        return msg(
          "Delete source delay must be a non-negative integer (days).",
        );
      case "storage_invalid_max_upload_bytes":
        return msg("Max upload bytes must be a positive integer.");
      case "scheduler_invalid_global_max_concurrent":
        return msg(
          "Global max concurrent tasks must be a non-negative integer (0 = unlimited).",
        );
      case "scheduler_invalid_executor_preference":
        return msg("Select a valid executor preference.");
      case "scheduler_invalid_k8s_max_concurrent":
        return msg(
          "Kubernetes max concurrent tasks must be a non-negative integer.",
        );
      case "scheduler_invalid_lease_seconds":
        return msg("Task lease duration must be an integer >= 5 seconds.");
      case "scheduler_invalid_heartbeat_seconds":
        return msg("Heartbeat interval must be an integer >= 1 second.");
      case "scheduler_invalid_offline_after_seconds":
        return msg(
          "Offline threshold must be an integer >= 5 seconds.",
        );
      case "scheduler_invalid_offline_grace_seconds":
        return msg("Offline grace period must be a non-negative integer.");
      case "scheduler_invalid_paused_offline_grace_seconds":
        return msg(
          "Paused offline grace period must be a non-negative integer.",
        );
      case "scheduler_invalid_max_attempts":
        return msg("Max task attempts must be an integer >= 1.");
      case "scheduler_invalid_retry_backoff_seconds":
        return msg("Retry backoff must be a non-negative integer.");
      case "crawler_invalid_browser_windows":
        return msg("Default browser windows must be an integer >= 1.");
      case "crawler_invalid_agent_cpu":
        return msg("Agent CPU per browser must be a positive number.");
      case "crawler_invalid_agent_mem":
        return msg("Agent memory per browser must be a positive integer.");
      case "crawler_invalid_min_free_disk":
        return msg("Minimum free disk must be a non-negative integer.");
      case "not_allowed":
        return msg("Superuser privileges are required.");
      default:
        return code || msg("Request failed.");
    }
  }

  private buildParsedForm(): SystemSettingsOut {
    const d = this.draft;
    return {
      storage: {
        highWatermarkPercent: parseStrictNumber(d.highWatermarkPercent),
        nominalUnlimitedBytes: parseStrictNumber(d.nominalUnlimitedBytes),
        replicaCount:
          d.replicaMode === "all"
            ? "all"
            : parseStrictNumber(d.replicaCountValue),
        healthIntervalMinutes: parseStrictNumber(d.healthIntervalMinutes),
        quickCheckCron: d.quickCheckCron,
        deepCheckNewUploads: d.deepCheckNewUploads,
        deepCheckMaxMBps: parseStrictNumber(d.deepCheckMaxMBps),
        deleteSourceAfterDays: parseStrictNumber(d.deleteSourceAfterDays),
        maxUploadBytes: parseStrictNumber(d.maxUploadBytes),
      },
      security: {
        privateEndpointAllowlist: parseAllowlistText(
          d.privateEndpointAllowlistText,
        ),
        storageEndpointAllowlist: parseAllowlistText(
          d.storageEndpointAllowlistText,
        ),
        requireHttpsForAgents: d.requireHttpsForAgents,
      },
      scheduler: {
        globalMaxConcurrent: parseStrictNumber(d.globalMaxConcurrent),
        executorPreference: d.executorPreference,
        k8sExecutorEnabled: d.k8sExecutorEnabled,
        k8sMaxConcurrent: parseStrictNumber(d.k8sMaxConcurrent),
        leaseSeconds: parseStrictNumber(d.leaseSeconds),
        heartbeatSeconds: parseStrictNumber(d.heartbeatSeconds),
        offlineAfterSeconds: parseStrictNumber(d.offlineAfterSeconds),
        offlineGraceSeconds: parseStrictNumber(d.offlineGraceSeconds),
        pausedOfflineGraceSeconds: parseStrictNumber(
          d.pausedOfflineGraceSeconds,
        ),
        maxAttempts: parseStrictNumber(d.maxAttempts),
        retryBackoffSeconds: parseStrictNumber(d.retryBackoffSeconds),
        dispatchPaused: d.dispatchPaused,
      },
      crawlerResources: {
        defaultBrowserWindows: parseStrictNumber(d.defaultBrowserWindows),
        agentCpuPerBrowser: parseStrictNumber(d.agentCpuPerBrowser),
        agentMemPerBrowser: parseStrictNumber(d.agentMemPerBrowser),
        minFreeDisk: parseStrictNumber(d.minFreeDisk),
        k8sCrawlerCpu: d.k8sCrawlerCpu.trim() || null,
        k8sCrawlerMemory: d.k8sCrawlerMemory.trim() || null,
      },
    };
  }

  private async onSubmitSettings(e: SubmitEvent) {
    e.preventDefault();
    if (this.isFormLocked) {
      return;
    }

    this.saveError = null;
    this.saveSuccessMessage = null;

    const parsed = this.buildParsedForm();
    const errors = validateSystemSettingsForm(parsed);
    if (errors.length > 0) {
      this.saveError = this.formatErrorCode(errors[0]);
      return;
    }

    const payload = buildSystemSettingsUpdate(parsed);

    this.isSaving = true;
    try {
      const saved = await this.api.fetch<SystemSettingsOut>("/sd/settings", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      this.loadedSettings = saved;
      this.draft = toDraftStrings(saved);
      const message = msg("System settings saved.");
      this.saveSuccessMessage = message;
      this.notify.toast({ message, variant: "success" });
    } catch (err) {
      const formatted = this.formatError(err);
      this.saveError = formatted;
      this.notify.toast({ message: formatted, variant: "danger" });
    } finally {
      this.isSaving = false;
    }
  }

  private resetDraftToLoaded() {
    this.draft = toDraftStrings(this.loadedSettings);
    this.saveError = null;
    this.saveSuccessMessage = null;
  }

  private bytesHint(raw: string): string {
    const num = parseStrictNumber(raw);
    if (!Number.isFinite(num) || num < 0) {
      return "";
    }
    return formatStorageBytes(num);
  }

  private renderStorageSection() {
    const d = this.draft;
    const disabled = this.isFormLocked;

    return html`
      <section
        aria-labelledby="sd-settings-storage-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-4 border-b border-neutral-100 pb-3">
          <h2
            id="sd-settings-storage-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Storage Policy")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Configure capacity watermarks, replication, health checks, and file verification.",
            )}
          </p>
        </div>

        <div class="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
          <sl-input
            name="highWatermarkPercent"
            type="number"
            min="50"
            max="100"
            step="1"
            required
            label=${msg("High Watermark (%)")}
            help-text=${msg("Pool buckets above this usage stop receiving new writes (50–100).")}
            ?disabled=${disabled}
            .value=${d.highWatermarkPercent}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                highWatermarkPercent: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="nominalUnlimitedBytes"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Nominal Unlimited Quota (bytes)")}
            help-text=${this.bytesHint(d.nominalUnlimitedBytes) ||
            msg("Assumed capacity when a bucket quota is 0 (unlimited).")}
            ?disabled=${disabled}
            .value=${d.nominalUnlimitedBytes}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                nominalUnlimitedBytes: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="maxUploadBytes"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Max Upload Size (bytes)")}
            help-text=${this.bytesHint(d.maxUploadBytes) ||
            msg("Maximum size per artifact upload.")}
            ?disabled=${disabled}
            .value=${d.maxUploadBytes}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                maxUploadBytes: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="healthIntervalMinutes"
            type="number"
            min="1"
            max="1440"
            step="1"
            required
            label=${msg("Health Check Interval (minutes)")}
            help-text=${msg("1 to 1440 minutes.")}
            ?disabled=${disabled}
            .value=${d.healthIntervalMinutes}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                healthIntervalMinutes: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="quickCheckCron"
            required
            label=${msg("Quick Verify Cron")}
            placeholder="0 3 * * 0"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            help-text=${msg("Cron schedule for periodic quick existence checks.")}
            ?disabled=${disabled}
            .value=${d.quickCheckCron}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                quickCheckCron: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="deepCheckMaxMBps"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Deep Check Rate Limit (MB/s)")}
            help-text=${msg("Minimum 1 MB/s.")}
            ?disabled=${disabled}
            .value=${d.deepCheckMaxMBps}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                deepCheckMaxMBps: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="deleteSourceAfterDays"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Delete Migration Source After (days)")}
            help-text=${msg("0 = delete immediately after migration verification.")}
            ?disabled=${disabled}
            .value=${d.deleteSourceAfterDays}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                deleteSourceAfterDays: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <div class="space-y-2">
            <sl-switch
              ?checked=${d.replicaMode === "all"}
              ?disabled=${disabled}
              @sl-change=${(e: Event) => {
                const checked = (e.target as SlSwitch).checked;
                this.draft = {
                  ...this.draft,
                  replicaMode: checked ? "all" : "count",
                };
              }}
            >
              ${msg("Replicate to all replica buckets")}
            </sl-switch>

            ${d.replicaMode === "count"
              ? html`
                  <sl-input
                    name="replicaCount"
                    type="number"
                    min="0"
                    step="1"
                    required
                    label=${msg("Replica Count")}
                    help-text=${msg("Number of replica copies (0 = disabled).")}
                    ?disabled=${disabled}
                    .value=${d.replicaCountValue}
                    @sl-input=${(e: SlInputEvent) => {
                      this.draft = {
                        ...this.draft,
                        replicaCountValue: (e.target as HTMLInputElement)
                          .value,
                      };
                    }}
                  ></sl-input>
                `
              : nothing}
          </div>

          <div class="flex items-center">
            <sl-switch
              ?checked=${d.deepCheckNewUploads}
              ?disabled=${disabled}
              .helpText=${msg(
                "Verify SHA-256 checksums immediately on newly uploaded files.",
              )}
              @sl-change=${(e: Event) => {
                this.draft = {
                  ...this.draft,
                  deepCheckNewUploads: (e.target as SlSwitch).checked,
                };
              }}
            >
              ${msg("Deep-check new uploads")}
            </sl-switch>
          </div>
        </div>
      </section>
    `;
  }

  private renderSecuritySection() {
    const d = this.draft;
    const disabled = this.isFormLocked;

    return html`
      <section
        aria-labelledby="sd-settings-security-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-4 border-b border-neutral-100 pb-3">
          <h2
            id="sd-settings-security-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Security & SSRF Allowlists")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Control outbound connections to private/internal hosts and agent TLS requirements.",
            )}
          </p>
        </div>

        <div class="grid gap-4 md:grid-cols-2">
          <sl-textarea
            name="privateEndpointAllowlist"
            label=${msg("Private Endpoint Allowlist")}
            rows="4"
            placeholder="10.0.0.0/8&#10;internal.example.local"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            help-text=${msg(
              "Newline or comma-separated hosts/CIDRs allowed for webhooks and S3 storage.",
            )}
            ?disabled=${disabled}
            .value=${d.privateEndpointAllowlistText}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                privateEndpointAllowlistText: (
                  e.target as HTMLTextAreaElement
                ).value,
              };
            }}
          ></sl-textarea>

          <sl-textarea
            name="storageEndpointAllowlist"
            label=${msg("Storage-Only Endpoint Allowlist")}
            rows="4"
            placeholder="minio.storage.svc.cluster.local"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            help-text=${msg(
              "Newline or comma-separated hosts/CIDRs trusted exclusively by S3 storage checks.",
            )}
            ?disabled=${disabled}
            .value=${d.storageEndpointAllowlistText}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                storageEndpointAllowlistText: (
                  e.target as HTMLTextAreaElement
                ).value,
              };
            }}
          ></sl-textarea>
        </div>

        <div class="mt-4">
          <sl-switch
            ?checked=${d.requireHttpsForAgents}
            ?disabled=${disabled}
            .helpText=${msg(
              "Require HTTPS for external crawler node agent connections.",
            )}
            @sl-change=${(e: Event) => {
              this.draft = {
                ...this.draft,
                requireHttpsForAgents: (e.target as SlSwitch).checked,
              };
            }}
          >
            ${msg("Require HTTPS for node agents")}
          </sl-switch>
        </div>
      </section>
    `;
  }

  private renderSchedulerSection() {
    const d = this.draft;
    const disabled = this.isFormLocked;

    return html`
      <section
        aria-labelledby="sd-settings-scheduler-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-4 border-b border-neutral-100 pb-3">
          <h2
            id="sd-settings-scheduler-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Scheduler & Task Leases")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Tune executor routing, concurrency limits, lease heartbeats, and retry behavior.",
            )}
          </p>
        </div>

        <div class="mb-4 flex flex-wrap gap-6">
          <sl-switch
            ?checked=${d.dispatchPaused}
            ?disabled=${disabled}
            @sl-change=${(e: Event) => {
              this.draft = {
                ...this.draft,
                dispatchPaused: (e.target as SlSwitch).checked,
              };
            }}
          >
            ${msg("Pause task dispatch")}
          </sl-switch>

          <sl-switch
            ?checked=${d.k8sExecutorEnabled}
            ?disabled=${disabled}
            @sl-change=${(e: Event) => {
              this.draft = {
                ...this.draft,
                k8sExecutorEnabled: (e.target as SlSwitch).checked,
              };
            }}
          >
            ${msg("Enable Kubernetes executor")}
          </sl-switch>
        </div>

        <div class="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
          <sl-select
            name="executorPreference"
            label=${msg("Executor Preference")}
            hoist
            ?disabled=${disabled}
            .value=${d.executorPreference}
            @sl-change=${(e: SlSelectEvent) => {
              this.draft = {
                ...this.draft,
                executorPreference: (e.target as HTMLSelectElement)
                  .value as ExecutorPreference,
              };
            }}
          >
            <sl-option value="prefer_nodes">
              ${msg("Prefer external nodes")}
            </sl-option>
            <sl-option value="prefer_k8s">
              ${msg("Prefer Kubernetes")}
            </sl-option>
            <sl-option value="nodes_only">
              ${msg("External nodes only")}
            </sl-option>
            <sl-option value="k8s_only">
              ${msg("Kubernetes only")}
            </sl-option>
          </sl-select>

          <sl-input
            name="globalMaxConcurrent"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Global Max Concurrent Tasks")}
            help-text=${msg("0 = unlimited.")}
            ?disabled=${disabled}
            .value=${d.globalMaxConcurrent}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                globalMaxConcurrent: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="k8sMaxConcurrent"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("K8s Max Concurrent Tasks")}
            help-text=${msg("0 = unlimited.")}
            ?disabled=${disabled}
            .value=${d.k8sMaxConcurrent}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                k8sMaxConcurrent: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="leaseSeconds"
            type="number"
            min="5"
            step="1"
            required
            label=${msg("Lease Duration (seconds)")}
            help-text=${msg("Minimum 5 seconds.")}
            ?disabled=${disabled}
            .value=${d.leaseSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                leaseSeconds: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="heartbeatSeconds"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Heartbeat Interval (seconds)")}
            help-text=${msg("Minimum 1 second.")}
            ?disabled=${disabled}
            .value=${d.heartbeatSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                heartbeatSeconds: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="offlineAfterSeconds"
            type="number"
            min="5"
            step="1"
            required
            label=${msg("Offline Threshold (seconds)")}
            help-text=${msg("Minimum 5 seconds.")}
            ?disabled=${disabled}
            .value=${d.offlineAfterSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                offlineAfterSeconds: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="offlineGraceSeconds"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Offline Grace Period (seconds)")}
            ?disabled=${disabled}
            .value=${d.offlineGraceSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                offlineGraceSeconds: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="pausedOfflineGraceSeconds"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Paused Offline Grace (seconds)")}
            ?disabled=${disabled}
            .value=${d.pausedOfflineGraceSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                pausedOfflineGraceSeconds: (e.target as HTMLInputElement)
                  .value,
              };
            }}
          ></sl-input>

          <sl-input
            name="maxAttempts"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Max Retry Attempts")}
            help-text=${msg("Minimum 1 attempt.")}
            ?disabled=${disabled}
            .value=${d.maxAttempts}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                maxAttempts: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="retryBackoffSeconds"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Retry Backoff (seconds)")}
            ?disabled=${disabled}
            .value=${d.retryBackoffSeconds}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                retryBackoffSeconds: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>
        </div>
      </section>
    `;
  }

  private renderCrawlerResourcesSection() {
    const d = this.draft;
    const disabled = this.isFormLocked;

    return html`
      <section
        aria-labelledby="sd-settings-crawler-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-4 border-b border-neutral-100 pb-3">
          <h2
            id="sd-settings-crawler-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Crawler Resources")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Default per-crawl browser window sizing and executor CPU/memory/disk reservations.",
            )}
          </p>
        </div>

        <div class="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
          <sl-input
            name="defaultBrowserWindows"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Default Browser Windows")}
            help-text=${msg("Minimum 1 window.")}
            ?disabled=${disabled}
            .value=${d.defaultBrowserWindows}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                defaultBrowserWindows: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="agentCpuPerBrowser"
            type="number"
            min="0.01"
            step="any"
            required
            label=${msg("Agent CPU per Browser")}
            help-text=${msg("CPU cores per browser window (must be > 0).")}
            ?disabled=${disabled}
            .value=${d.agentCpuPerBrowser}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                agentCpuPerBrowser: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="agentMemPerBrowser"
            type="number"
            min="1"
            step="1"
            required
            label=${msg("Agent Memory per Browser (bytes)")}
            help-text=${this.bytesHint(d.agentMemPerBrowser) ||
            msg("Memory reservation per browser window.")}
            ?disabled=${disabled}
            .value=${d.agentMemPerBrowser}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                agentMemPerBrowser: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="minFreeDisk"
            type="number"
            min="0"
            step="1"
            required
            label=${msg("Minimum Free Disk (bytes)")}
            help-text=${this.bytesHint(d.minFreeDisk) ||
            msg("Minimum free disk required on agent nodes.")}
            ?disabled=${disabled}
            .value=${d.minFreeDisk}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                minFreeDisk: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="k8sCrawlerCpu"
            label=${msg("K8s Crawler CPU Limit (Optional)")}
            placeholder="1000m"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            ?disabled=${disabled}
            .value=${d.k8sCrawlerCpu}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                k8sCrawlerCpu: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <sl-input
            name="k8sCrawlerMemory"
            label=${msg("K8s Crawler Memory Limit (Optional)")}
            placeholder="2Gi"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            ?disabled=${disabled}
            .value=${d.k8sCrawlerMemory}
            @sl-input=${(e: SlInputEvent) => {
              this.draft = {
                ...this.draft,
                k8sCrawlerMemory: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>
        </div>
      </section>
    `;
  }

  render() {
    if (!this.userInfo?.isSuperAdmin) {
      return;
    }

    return html`
      <btrix-document-title
        title=${msg("System Settings – Admin")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="settings"></btrix-sd-admin-tabs>

      <div class="border-b border-neutral-200 bg-white">
        <header
          class="mx-auto box-border flex w-full max-w-screen-desktop flex-wrap items-center justify-between gap-3 px-3 py-4 md:py-6"
        >
          <h1 class="text-xl font-semibold text-neutral-900">
            ${msg("System Settings")}
          </h1>
          <sl-button
            type="button"
            size="small"
            ?loading=${this.isLoading}
            @click=${() => void this.fetchSettings()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh")}
          </sl-button>
        </header>
      </div>

      <main
        class="mx-auto box-border w-full max-w-screen-desktop px-3 py-6"
      >
        ${this.loadError
          ? html`
              <div class="mb-6">
                <btrix-alert variant="danger">${this.loadError}</btrix-alert>
              </div>
            `
          : nothing}

        <form class="space-y-6" @submit=${this.onSubmitSettings}>
          ${this.saveError
            ? html`<btrix-alert variant="danger">${this.saveError}</btrix-alert>`
            : nothing}
          ${this.saveSuccessMessage
            ? html`
                <btrix-alert variant="success" role="status">
                  ${this.saveSuccessMessage}
                </btrix-alert>
              `
            : nothing}

          ${this.renderStorageSection()}
          ${this.renderSecuritySection()}
          ${this.renderSchedulerSection()}
          ${this.renderCrawlerResourcesSection()}

          <div class="flex flex-wrap items-center justify-end gap-2">
            <sl-button
              type="button"
              size="small"
              ?disabled=${this.isFormLocked}
              @click=${this.resetDraftToLoaded}
            >
              ${msg("Reset Changes")}
            </sl-button>
            <sl-button
              type="submit"
              variant="primary"
              size="small"
              ?loading=${this.isSaving}
              ?disabled=${this.isFormLocked}
            >
              ${msg("Save Settings")}
            </sl-button>
          </div>
        </form>
      </main>
    `;
  }
}
