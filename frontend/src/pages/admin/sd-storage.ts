import { localized, msg, str } from "@lit/localize";
import type {
  SlRadioGroup,
  SlSelect,
  SlSelectEvent,
} from "@shoelace-style/shoelace";
import { html, nothing, type TemplateResult } from "lit";
import { customElement, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import needLogin from "@/decorators/needLogin";
import {
  buildOrgStoragePolicy,
  computeUsagePercent,
  formatStorageBytes,
  type HealthLogEntry,
  type OrgStoragePolicy,
  type OrgStoragePolicyMode,
  type ProbeResult,
  type StorageBackendOut,
  type StorageHealth,
  type StorageProvider,
  type StorageRole,
  type StorageStatus,
  summarizeCapacity,
} from "@/features/sd/storage-form";
import type { APIPaginatedList } from "@/types/api";
import { isApiError } from "@/utils/api";
import type { OrgData } from "@/utils/orgs";

import "@/features/sd/admin-tabs";
import "@/features/sd/storage-dialog";
import "@/features/sd/storage-ops-panel";

interface HealthCheckOut {
  storage: StorageBackendOut;
  probe: ProbeResult;
}

@customElement("btrix-sd-storage")
@localized()
@needLogin
export class SdStoragePage extends BtrixElement {
  @state()
  private storages: StorageBackendOut[] = [];

  @state()
  private isLoadingStorages = false;

  @state()
  private storagesError: string | null = null;

  @state()
  private orgs: OrgData[] = [];

  @state()
  private isLoadingOrgs = false;

  // Add / Edit dialog state
  @state()
  private dialogOpen = false;

  @state()
  private editingStorage: StorageBackendOut | null = null;

  // Per-bucket action state
  @state()
  private busyStorageIds: Record<string, boolean> = {};

  @state()
  private expandedHealthIds: Record<string, boolean> = {};

  // Delete confirmation dialog state
  @state()
  private deleteTarget: StorageBackendOut | null = null;

  @state()
  private isDeleting = false;

  @state()
  private deleteError: string | null = null;

  // Organization storage policy state
  @state()
  private selectedOrgId = "";

  @state()
  private policyMode: OrgStoragePolicyMode = "pool";

  @state()
  private policyStorageId = "";

  @state()
  private isLoadingPolicy = false;

  @state()
  private isSavingPolicy = false;

  @state()
  private policyError: string | null = null;

  @state()
  private loadedPolicyOrgId = "";

  private policyRequest = 0;
  private storageRequest = 0;

  private get policyEditable() {
    return (
      Boolean(this.selectedOrgId) &&
      this.loadedPolicyOrgId === this.selectedOrgId &&
      !this.isLoadingPolicy &&
      !this.isSavingPolicy
    );
  }

  private get canSavePolicy() {
    return (
      this.policyEditable &&
      (this.policyMode === "pool" ||
        this.storages.some(
          (s) =>
            s.id === this.policyStorageId &&
            s.role === "pool" &&
            s.status === "active",
        ))
    );
  }

  // Failed checks drawer state (wired to btrix-sd-storage-ops-panel)
  @state()
  private failedChecksStorageId: string | null = null;

  @state()
  private failedChecksDrawerOpen = false;

  firstUpdated() {
    if (this.userInfo?.isSuperAdmin) {
      void this.loadInitialData();
    }
  }

  private async loadInitialData() {
    await Promise.all([this.fetchStorages(), this.fetchOrgs()]);
  }

  private async fetchStorages() {
    const request = ++this.storageRequest;
    this.isLoadingStorages = true;
    this.storagesError = null;
    try {
      const storages = await this.api.fetch<StorageBackendOut[]>(
        "/sd/storages",
      );
      if (request === this.storageRequest) this.storages = storages;
    } catch (err) {
      if (request === this.storageRequest)
        this.storagesError = this.formatError(err);
    } finally {
      if (request === this.storageRequest) this.isLoadingStorages = false;
    }
  }

  private async fetchOrgs() {
    this.isLoadingOrgs = true;
    try {
      const orgs = new Map<string, OrgData>();
      for (let page = 1; ; page++) {
        const data = await this.api.fetch<APIPaginatedList<OrgData>>(
          `/orgs?sortBy=name&pageSize=100&page=${page}`,
        );
        for (const org of data.items) orgs.set(org.id, org);
        if (!data.items.length || page * data.pageSize >= data.total) break;
      }
      this.orgs = Array.from(orgs.values());
      if (!this.selectedOrgId && this.orgs.length > 0) {
        this.selectedOrgId = this.orgs[0].id;
        void this.fetchOrgPolicy(this.selectedOrgId);
      }
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.isLoadingOrgs = false;
    }
  }

  private async fetchOrgPolicy(orgId: string) {
    const request = ++this.policyRequest;
    this.loadedPolicyOrgId = "";
    this.policyMode = "pool";
    this.policyStorageId = "";
    this.policyError = null;
    this.isLoadingPolicy = Boolean(orgId);
    if (!orgId) return;
    try {
      const policy = await this.api.fetch<OrgStoragePolicy>(
        `/orgs/${encodeURIComponent(orgId)}/sd-storage-policy`,
      );
      if (request !== this.policyRequest || orgId !== this.selectedOrgId)
        return;
      this.loadedPolicyOrgId = orgId;
      this.policyMode = policy.mode;
      this.policyStorageId = policy.storageId ?? "";
    } catch (err) {
      if (request === this.policyRequest)
        this.policyError = this.formatError(err);
    } finally {
      if (request === this.policyRequest) this.isLoadingPolicy = false;
    }
  }

  private formatError(err: unknown): string {
    if (isApiError(err)) {
      if (
        err.errorCode &&
        typeof err.errorCode === "object" &&
        "code" in err.errorCode
      ) {
        const detail = err.errorCode as {
          code?: string;
          result?: ProbeResult;
        };
        const codeMsg = this.formatErrorCode(
          detail.code || "storage_test_failed",
        );
        if (detail.result?.error) {
          return `${codeMsg} (${detail.result.error})`;
        }
        return codeMsg;
      }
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
      case "storage_not_found":
        return msg("Storage bucket was not found.");
      case "org_not_found":
        return msg("Selected organization was not found.");
      case "storage_pinned_by_org":
        return msg(
          "Cannot disable, set read-only, or delete a bucket while an organization is pinned to it.",
        );
      case "storage_test_failed":
        return msg(
          "Connection test failed. Verify bucket credentials and reachability.",
        );
      case "storage_protected":
        return msg(
          "This default bucket is protected by system configuration and cannot be deleted.",
        );
      case "storage_used_by_org":
        return msg(
          "Cannot delete a bucket referenced by an organization's legacy storage settings.",
        );
      case "storage_in_use":
        return msg(
          "Cannot delete a bucket that still holds files, replicas, or active jobs.",
        );
      case "storage_disabled":
        return msg("Health checks are disabled for disabled buckets.");
      case "storage_not_pool":
        return msg("Only pool buckets can be pinned to an organization.");
      case "storage_not_writable":
        return msg(
          "Pinned bucket must have status set to Enabled before assigning to an organization.",
        );
      case "storage_id_required":
        return msg("Please select a pool bucket to pin.");
      case "storage_policy_invalid_mode":
        return msg("Invalid storage policy mode.");
      default:
        return code || msg("Request failed.");
    }
  }

  private setBusy(storageId: string, busy: boolean) {
    if (busy) {
      this.busyStorageIds = { ...this.busyStorageIds, [storageId]: true };
    } else {
      const next = { ...this.busyStorageIds };
      delete next[storageId];
      this.busyStorageIds = next;
    }
  }

  private isBusy(storageId: string): boolean {
    return Boolean(this.busyStorageIds[storageId]);
  }

  private replaceStorage(updated: StorageBackendOut) {
    this.storageRequest++;
    this.isLoadingStorages = false;
    this.storages = this.storages.map((s) =>
      s.id === updated.id ? updated : s,
    );
  }

  private openAddDialog() {
    this.editingStorage = null;
    this.dialogOpen = true;
  }

  private openEditDialog(bucket: StorageBackendOut) {
    this.editingStorage = bucket;
    this.dialogOpen = true;
  }

  private async onStatusChange(
    bucket: StorageBackendOut,
    nextStatus: StorageStatus,
    selectEl: SlSelect,
  ) {
    if (nextStatus === bucket.status) {
      return;
    }
    this.setBusy(bucket.id, true);
    try {
      const updated = await this.api.fetch<StorageBackendOut>(
        `/sd/storages/${encodeURIComponent(bucket.id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ status: nextStatus }),
        },
      );
      this.replaceStorage(updated);
      this.notify.toast({
        message: msg(
          str`Updated "${bucket.name}" status to ${this.statusLabel(
            updated.status,
          )}.`,
        ),
        variant: "success",
      });
    } catch (err) {
      selectEl.value = bucket.status;
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setBusy(bucket.id, false);
    }
  }

  private async onCheckHealth(bucket: StorageBackendOut) {
    if (bucket.status === "disabled") {
      return;
    }
    this.setBusy(bucket.id, true);
    try {
      const res = await this.api.fetch<HealthCheckOut>(
        `/sd/storages/${encodeURIComponent(bucket.id)}/check-health`,
        { method: "POST" },
      );
      this.replaceStorage(res.storage);
      const totalMs = res.probe.steps.reduce((sum, step) => sum + step.ms, 0);
      if (res.probe.ok) {
        this.notify.toast({
          message: msg(
            str`Health check passed for "${bucket.name}" (${totalMs} ms).`,
          ),
          variant: "success",
        });
      } else {
        this.notify.toast({
          message: msg(
            str`Health check failed for "${bucket.name}": ${
              res.probe.error ?? "unknown error"
            }`,
          ),
          variant: "danger",
        });
      }
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setBusy(bucket.id, false);
    }
  }

  private async onRecalculateUsage(bucket: StorageBackendOut) {
    this.setBusy(bucket.id, true);
    try {
      await this.api.fetch<StorageBackendOut>(
        `/sd/storages/${encodeURIComponent(bucket.id)}/recalculate`,
        { method: "POST" },
      );
      await this.fetchStorages();
      this.notify.toast({
        message: msg(str`Recalculated usage for "${bucket.name}".`),
        variant: "success",
      });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setBusy(bucket.id, false);
    }
  }

  private openDeleteDialog(bucket: StorageBackendOut) {
    if (bucket.locked) {
      return;
    }
    this.deleteTarget = bucket;
    this.deleteError = null;
  }

  private closeDeleteDialog() {
    if (this.isDeleting) {
      return;
    }
    this.deleteTarget = null;
    this.deleteError = null;
  }

  private async onConfirmDelete() {
    const target = this.deleteTarget;
    if (!target || this.isDeleting) {
      return;
    }
    this.isDeleting = true;
    this.deleteError = null;
    try {
      await this.api.fetch<{ success: boolean }>(
        `/sd/storages/${encodeURIComponent(target.id)}`,
        { method: "DELETE" },
      );
      this.storageRequest++;
      this.isLoadingStorages = false;
      this.storages = this.storages.filter((s) => s.id !== target.id);
      if (this.policyStorageId === target.id) {
        this.policyStorageId = "";
      }
      if (this.failedChecksStorageId === target.id) {
        this.failedChecksDrawerOpen = false;
        this.failedChecksStorageId = null;
      }
      this.deleteTarget = null;
      this.notify.toast({
        message: msg(str`Deleted storage bucket "${target.name}".`),
        variant: "success",
      });
    } catch (err) {
      this.deleteError = this.formatError(err);
    } finally {
      this.isDeleting = false;
    }
  }

  private async onSavePolicy(e: SubmitEvent) {
    e.preventDefault();
    if (!this.canSavePolicy) return;
    const orgId = this.selectedOrgId;
    const request = this.policyRequest;
    this.policyError = null;
    let payload: OrgStoragePolicy;
    try {
      payload = buildOrgStoragePolicy(this.policyMode, this.policyStorageId);
    } catch (err) {
      this.policyError = this.formatError(err);
      return;
    }

    this.isSavingPolicy = true;
    try {
      const saved = await this.api.fetch<OrgStoragePolicy>(
        `/orgs/${encodeURIComponent(orgId)}/sd-storage-policy`,
        {
          method: "PUT",
          body: JSON.stringify(payload),
        },
      );
      if (request !== this.policyRequest || orgId !== this.selectedOrgId)
        return;
      this.policyMode = saved.mode;
      this.policyStorageId = saved.storageId ?? "";
      this.notify.toast({
        message: msg("Organization storage policy updated."),
        variant: "success",
      });
    } catch (err) {
      if (request === this.policyRequest)
        this.policyError = this.formatError(err);
    } finally {
      this.isSavingPolicy = false;
    }
  }

  private providerLabel(provider: StorageProvider): string {
    switch (provider) {
      case "s3":
        return "AWS S3";
      case "r2":
        return "Cloudflare R2";
      case "b2":
        return "Backblaze B2";
      case "minio":
        return "MinIO";
      case "other":
      default:
        return msg("Other");
    }
  }

  private statusLabel(status: StorageStatus): string {
    switch (status) {
      case "active":
        return msg("Enabled");
      case "readonly":
        return msg("Read-only");
      case "disabled":
        return msg("Disabled");
      default:
        return status;
    }
  }

  private healthBadgeVariant(
    health: StorageHealth,
  ): "success" | "warning" | "danger" | "neutral" {
    switch (health) {
      case "ok":
        return "success";
      case "degraded":
        return "warning";
      case "failed":
        return "danger";
      case "unknown":
      default:
        return "neutral";
    }
  }

  private healthLabel(health: StorageHealth): string {
    switch (health) {
      case "ok":
        return msg("Healthy");
      case "degraded":
        return msg("Degraded");
      case "failed":
        return msg("Failed");
      case "unknown":
      default:
        return msg("Unknown");
    }
  }

  private latestHealthEntry(bucket: StorageBackendOut): HealthLogEntry | null {
    if (bucket.healthLog.length === 0) {
      return null;
    }
    return bucket.healthLog[bucket.healthLog.length - 1];
  }

  private toggleHealthDetail(storageId: string) {
    this.expandedHealthIds = {
      ...this.expandedHealthIds,
      [storageId]: !this.expandedHealthIds[storageId],
    };
  }

  private renderHealthCell(bucket: StorageBackendOut) {
    const latest = this.latestHealthEntry(bucket);
    const expanded = Boolean(this.expandedHealthIds[bucket.id]);
    const tooltipText = latest
      ? latest.error
        ? `${latest.ms} ms · ${latest.error}`
        : `${latest.ms} ms · ${this.localize.date(latest.at)}`
      : msg("No health checks recorded yet.");

    return html`
      <div class="space-y-1">
        <div class="flex items-center gap-1.5">
          <sl-tooltip content=${tooltipText}>
            <btrix-badge
              variant=${this.healthBadgeVariant(bucket.health)}
              outline
            >
              ${this.healthLabel(bucket.health)}
            </btrix-badge>
          </sl-tooltip>
          ${
            latest
              ? html`
                <button
                  type="button"
                  class="rounded px-1 py-0.5 text-xs text-neutral-500 underline-offset-2 hover:bg-neutral-100 hover:text-neutral-800 hover:underline focus-visible:outline-2 focus-visible:outline-primary-600"
                  aria-expanded=${expanded ? "true" : "false"}
                  aria-label=${msg(
                    str`Toggle health check details for ${bucket.name}`,
                  )}
                  @click=${() => this.toggleHealthDetail(bucket.id)}
                >
                  ${latest.ms} ms
                </button>
              `
              : nothing
          }
        </div>
        ${
          latest?.error && !expanded
            ? html`
              <div
                class="max-w-48 truncate font-mono text-xs text-danger-600"
                title=${latest.error}
              >
                ${latest.error}
              </div>
            `
            : nothing
        }
        ${
          expanded && latest
            ? html`
              <div
                class="rounded border border-neutral-200 bg-neutral-50 p-2 text-xs text-neutral-700"
              >
                <div>
                  ${msg("Checked")}: ${this.localize.date(latest.at)}
                </div>
                <div>${msg("Latency")}: ${latest.ms} ms</div>
                ${
                  latest.error
                    ? html`<div class="mt-0.5 break-all font-mono text-danger-600">
                      ${latest.error}
                    </div>`
                    : html`<div class="mt-0.5 text-success-700">
                      ${msg("Probe OK")}
                    </div>`
                }
              </div>
            `
            : nothing
        }
      </div>
    `;
  }

  private renderUsageCell(bucket: StorageBackendOut) {
    const hasQuota = bucket.quotaBytes > 0;
    const pct = computeUsagePercent(bucket.usedBytes, bucket.quotaBytes);
    return html`
      <div class="min-w-44 space-y-1">
        <div class="flex items-baseline justify-between gap-2 text-xs">
          <span class="font-medium text-neutral-900">
            ${formatStorageBytes(bucket.usedBytes)}
          </span>
          <span class="text-neutral-500">
            / ${
              hasQuota
                ? formatStorageBytes(bucket.quotaBytes)
                : msg("Unlimited")
            }
          </span>
        </div>
        ${
          hasQuota
            ? html`
              <sl-progress-bar
                value=${pct}
                label=${msg(str`${bucket.name} storage usage`)}
                class="[--height:6px] ${
                  pct >= 90
                    ? "[--indicator-color:var(--sl-color-danger-600)]"
                    : pct >= 75
                    ? "[--indicator-color:var(--sl-color-warning-600)]"
                    : ""
                }"
              ></sl-progress-bar>
            `
            : nothing
        }
        <div class="flex flex-wrap items-center gap-x-2 text-xs text-neutral-500">
          <span>
            ${this.localize.number(bucket.objectCount)} ${msg("objects")}
          </span>
          ${
            bucket.role === "replica" || bucket.replicaBytes > 0
              ? html`
                <span>
                  · ${msg("Replica")}: ${formatStorageBytes(
                  bucket.replicaBytes,
                )}
                </span>
              `
              : nothing
          }
        </div>
      </div>
    `;
  }

  private renderBucketRow(bucket: StorageBackendOut) {
    const busy = this.isBusy(bucket.id);
    const deleteDisabledReason = msg(
      "Cannot delete a locked bucket that holds files or replicas.",
    );

    return html`
      <tr class="hover:bg-neutral-50">
        <th
          scope="row"
          class="min-w-52 px-4 py-3 text-left align-top font-normal"
        >
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="font-medium text-neutral-900">${bucket.name}</span>
            ${
              bucket.locked
                ? html`
                  <sl-tooltip
                    content=${msg(
                      "Holds files or replicas; endpoint, bucket, and prefix are locked.",
                    )}
                  >
                    <btrix-badge variant="neutral" outline>
                      <sl-icon name="lock-fill" class="mr-1 text-[10px]"></sl-icon>
                      ${msg("Locked")}
                    </btrix-badge>
                  </sl-tooltip>
                `
                : nothing
            }
          </div>
          <div class="mt-0.5 font-mono text-xs text-neutral-500">
            ${bucket.id}
          </div>
          <div
            class="mt-0.5 max-w-xs truncate font-mono text-xs text-neutral-400"
            title="${bucket.endpointUrl}${bucket.bucket}/${bucket.prefix}"
          >
            ${bucket.bucket}${bucket.prefix ? `/${bucket.prefix}` : ""}
          </div>
        </th>

        <td class="whitespace-nowrap px-4 py-3 align-top">
          <div class="text-sm text-neutral-800">
            ${this.providerLabel(bucket.provider)}
          </div>
          <div class="mt-1">
            <btrix-badge
              variant=${bucket.role === "pool" ? "primary" : "sky"}
              outline
            >
              ${bucket.role === "pool" ? msg("Pool") : msg("Replica")}
            </btrix-badge>
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top">
          <sl-select
            size="small"
            class="w-32"
            hoist
            aria-label=${msg(str`Status for ${bucket.name}`)}
            ?disabled=${busy}
            .value=${bucket.status}
            @sl-change=${(e: SlSelectEvent) => {
              const selectEl = e.target as SlSelect;
              void this.onStatusChange(
                bucket,
                selectEl.value as StorageStatus,
                selectEl,
              );
            }}
          >
            <sl-option value="active">${msg("Enabled")}</sl-option>
            <sl-option value="readonly">${msg("Read-only")}</sl-option>
            <sl-option value="disabled">${msg("Disabled")}</sl-option>
          </sl-select>
        </td>

        <td class="px-4 py-3 align-top">${this.renderHealthCell(bucket)}</td>

        <td class="px-4 py-3 align-top">${this.renderUsageCell(bucket)}</td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-600">
          <div>${msg("Priority")}: ${bucket.priority}</div>
          <div>${msg("Weight")}: ${bucket.weight}</div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 text-right align-top">
          <div class="inline-flex flex-wrap items-center justify-end gap-1">
            <sl-button
              size="small"
              aria-label=${msg(str`Edit ${bucket.name}`)}
              ?disabled=${busy}
              @click=${() => this.openEditDialog(bucket)}
            >
              ${msg("Edit")}
            </sl-button>

            <sl-button
              size="small"
              aria-label=${msg(str`Check health for ${bucket.name}`)}
              ?loading=${busy}
              ?disabled=${busy || bucket.status === "disabled"}
              @click=${() => void this.onCheckHealth(bucket)}
            >
              <sl-icon slot="prefix" name="heart-pulse"></sl-icon>
              ${msg("Check Health")}
            </sl-button>

            <sl-button
              size="small"
              aria-label=${msg(str`Recalculate usage for ${bucket.name}`)}
              ?disabled=${busy}
              @click=${() => void this.onRecalculateUsage(bucket)}
            >
              <sl-icon slot="prefix" name="calculator"></sl-icon>
              ${msg("Recalculate")}
            </sl-button>

            <sl-button
              size="small"
              aria-label=${msg(str`View failed checks for ${bucket.name}`)}
              @click=${() => {
                this.failedChecksStorageId = bucket.id;
                this.failedChecksDrawerOpen = true;
              }}
            >
              ${msg("Failed Checks")}
            </sl-button>

            ${
              bucket.locked
                ? html`
                  <sl-tooltip content=${deleteDisabledReason}>
                    <sl-button
                      size="small"
                      variant="danger"
                      outline
                      aria-label=${msg(str`Delete ${bucket.name}`)}
                      disabled
                    >
                      ${msg("Delete")}
                    </sl-button>
                  </sl-tooltip>
                `
                : html`
                  <sl-button
                    size="small"
                    variant="danger"
                    outline
                    aria-label=${msg(str`Delete ${bucket.name}`)}
                    ?disabled=${busy}
                    @click=${() => this.openDeleteDialog(bucket)}
                  >
                    ${msg("Delete")}
                  </sl-button>
                `
            }
          </div>
        </td>
      </tr>
    `;
  }

  private renderCapacitySection() {
    if (!this.storages.length) return nothing;

    return html`
      <section
        aria-labelledby="sd-capacity-heading"
        class="space-y-4 rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
      >
        ${this.renderCapacity(
          "pool",
          html`<h2
            id="sd-capacity-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Total Capacity")}
          </h2>`,
        )}
        ${this.renderCapacity(
          "replica",
          html`<h3 class="text-sm font-medium text-neutral-900">
            ${msg("Replica Buckets")}
          </h3>`,
        )}
      </section>
    `;
  }

  private renderCapacity(role: StorageRole, heading: TemplateResult) {
    const buckets = this.storages.filter((bucket) => bucket.role === role);
    // The first heading names the whole section
    if (!buckets.length) return role === "pool" ? heading : nothing;

    const total = summarizeCapacity(buckets);
    const { percent, unlimitedCount } = total;
    const limited = total.quotaBytes > 0;
    const unlimitedUsed = formatStorageBytes(total.unlimitedUsedBytes);
    const used = limited ? formatStorageBytes(total.usedBytes) : unlimitedUsed;
    const quota = limited
      ? formatStorageBytes(total.quotaBytes)
      : msg("Unlimited");
    const free = formatStorageBytes(total.freeBytes);

    const bar = () => html`
      <sl-progress-bar
        value=${percent}
        label=${msg(str`${used} of ${quota} used`)}
        class="[--height:10px] ${
          percent >= 90
            ? "[--indicator-color:var(--sl-color-danger-600)]"
            : percent >= 75
            ? "[--indicator-color:var(--sl-color-warning-600)]"
            : ""
        }"
      ></sl-progress-bar>
      <div
        class="flex flex-wrap justify-between gap-x-4 gap-y-1 text-xs text-neutral-500"
      >
        <span>${msg(str`${this.localize.number(percent)}% used`)}</span>
        <span>${msg(str`${free} of quota left in enabled buckets`)}</span>
      </div>
    `;

    return html`
      <div class="space-y-2">
        <div class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
          ${heading}
          <div class="text-sm text-neutral-500">
            <span class="text-lg font-semibold text-neutral-900">${used}</span>
            / ${quota}
          </div>
        </div>
        ${limited ? bar() : nothing}
        ${
          unlimitedCount
            ? html`<p class="text-xs text-neutral-500">
              ${
                limited
                  ? msg(
                      str`Buckets without a quota are not part of the total: ${unlimitedCount}, holding ${unlimitedUsed}.`,
                    )
                  : msg(
                      "Edit a bucket and enter its quota to see the total capacity and a progress bar.",
                    )
              }
            </p>`
            : nothing
        }
      </div>
    `;
  }

  private renderBucketsSection() {
    return html`
      <section
        aria-labelledby="sd-buckets-heading"
        class="rounded-lg border border-neutral-200 bg-white shadow-sm"
      >
        <div
          class="flex flex-wrap items-center justify-between gap-3 border-b border-neutral-200 p-4"
        >
          <div>
            <h2
              id="sd-buckets-heading"
              class="text-base font-medium text-neutral-900"
            >
              ${msg("Storage Buckets")}
            </h2>
            <p class="text-xs text-neutral-500">
              ${msg(
                "Manage primary pool and replica S3-compatible buckets, health probes, and quotas.",
              )}
            </p>
          </div>
          <sl-button
            size="small"
            ?loading=${this.isLoadingStorages}
            @click=${() => void this.fetchStorages()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh")}
          </sl-button>
        </div>

        ${
          this.storagesError
            ? html`
              <div class="p-4">
                <btrix-alert variant="danger">${this.storagesError}</btrix-alert>
              </div>
            `
            : nothing
        }

        <div
          tabindex="0"
          role="region"
          aria-labelledby="sd-buckets-heading"
          class="overflow-x-auto"
        >
          ${
            this.isLoadingStorages && this.storages.length === 0
              ? html`
                <div class="flex items-center justify-center p-8 text-2xl">
                  <sl-spinner></sl-spinner>
                </div>
              `
              : this.storages.length === 0
              ? html`
                  <div class="p-8 text-center">
                    <p class="mb-3 text-sm text-neutral-500">
                      ${msg("No storage buckets configured yet.")}
                    </p>
                    <sl-button
                      variant="primary"
                      size="small"
                      @click=${this.openAddDialog}
                    >
                      <sl-icon slot="prefix" name="plus-lg"></sl-icon>
                      ${msg("Add Bucket")}
                    </sl-button>
                  </div>
                `
              : html`
                  <table class="w-full border-collapse text-left text-sm">
                    <caption class="sr-only">
                      ${msg("Configured S3-compatible storage buckets")}
                    </caption>
                    <thead
                      class="border-b border-neutral-200 bg-neutral-50 text-xs uppercase text-neutral-500"
                    >
                      <tr>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Bucket")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Provider / Role")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Status")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Health")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Usage / Quota")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Priority / Weight")}
                        </th>
                        <th
                          scope="col"
                          class="px-4 py-2.5 text-right font-medium"
                        >
                          ${msg("Actions")}
                        </th>
                      </tr>
                    </thead>
                    <tbody class="divide-y divide-neutral-100">
                      ${this.storages.map((b) => this.renderBucketRow(b))}
                    </tbody>
                  </table>
                `
          }
        </div>
      </section>
    `;
  }

  private renderOrgPolicySection() {
    const poolStorages = this.storages.filter((s) => s.role === "pool");
    const selectedPinnedBucket = poolStorages.find(
      (s) => s.id === this.policyStorageId,
    );

    return html`
      <section
        aria-labelledby="sd-org-policy-heading"
        class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
      >
        <div class="mb-4">
          <h2
            id="sd-org-policy-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Organization Storage Policy")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Choose whether an organization writes to the shared pool or is pinned to a specific active pool bucket.",
            )}
          </p>
        </div>

        ${
          this.policyError
            ? html`
              <div class="mb-4">
                <btrix-alert variant="danger">${this.policyError}</btrix-alert>
                ${
                  !this.loadedPolicyOrgId && this.selectedOrgId
                    ? html`<sl-button
                      size="small"
                      @click=${() =>
                        void this.fetchOrgPolicy(this.selectedOrgId)}
                    >${msg("Refresh")}</sl-button>`
                    : nothing
                }
              </div>
            `
            : nothing
        }

        <form class="grid gap-4 md:grid-cols-3 md:items-end" @submit=${
          this.onSavePolicy
        }>
          <sl-select
            label=${msg("Organization")}
            size="small"
            hoist
            ?disabled=${
              this.isSavingPolicy ||
              this.isLoadingOrgs ||
              this.orgs.length === 0
            }
            .value=${this.selectedOrgId}
            @sl-change=${(e: SlSelectEvent) => {
              this.selectedOrgId = (e.target as HTMLSelectElement).value;
              void this.fetchOrgPolicy(this.selectedOrgId);
            }}
          >
            ${this.orgs.map(
              (org) => html`<sl-option value=${org.id}>${org.name}</sl-option>`,
            )}
          </sl-select>

          <sl-radio-group
            label=${msg("Placement Mode")}
            size="small"
            ?disabled=${!this.policyEditable}
            .value=${this.policyMode}
            @sl-change=${(e: CustomEvent) => {
              const group = e.target as SlRadioGroup;
              this.policyMode = group.value as OrgStoragePolicyMode;
              if (this.policyMode === "pool") {
                this.policyStorageId = "";
              } else if (!this.policyStorageId && poolStorages.length > 0) {
                const activePool = poolStorages.find(
                  (s) => s.status === "active",
                );
                this.policyStorageId = activePool?.id ?? "";
              }
            }}
          >
            <div class="flex flex-wrap gap-4 pt-1">
              <sl-radio value="pool" ?disabled=${!this.policyEditable}>${msg(
      "Shared Pool",
    )}</sl-radio>
              <sl-radio value="pinned" ?disabled=${!this.policyEditable}>${msg(
      "Pinned to Bucket",
    )}</sl-radio>
            </div>
          </sl-radio-group>

          ${
            this.policyMode === "pinned"
              ? html`
                <sl-select
                  label=${msg("Pinned Pool Bucket")}
                  size="small"
                  hoist
                  required
                  ?disabled=${!this.policyEditable || poolStorages.length === 0}
                  .value=${this.policyStorageId}
                  @sl-change=${(e: SlSelectEvent) => {
                    this.policyStorageId = (
                      e.target as HTMLSelectElement
                    ).value;
                  }}
                >
                  ${poolStorages.map(
                    (s) => html`
                      <sl-option value=${s.id} ?disabled=${
                      s.status !== "active"
                    }>
                        ${s.name} (${s.id})${
                      s.status !== "active"
                        ? ` [${this.statusLabel(s.status)}]`
                        : ""
                    }
                      </sl-option>
                    `,
                  )}
                </sl-select>
              `
              : html`<div></div>`
          }

          <div class="flex flex-wrap items-center justify-between gap-3 md:col-span-3">
            <div class="text-xs text-neutral-500">
              ${
                this.isLoadingPolicy
                  ? msg("Loading organization policy...")
                  : this.policyMode === "pinned" &&
                    selectedPinnedBucket &&
                    selectedPinnedBucket.status !== "active"
                  ? html`<span class="text-warning-700">
                      ${msg(
                        "Warning: the selected bucket is not active; saving will be rejected until it is active.",
                      )}
                    </span>`
                  : nothing
              }
            </div>
            <sl-button
              type="submit"
              variant="primary"
              size="small"
              ?loading=${this.isSavingPolicy}
              ?disabled=${!this.canSavePolicy}
            >
              ${msg("Save Policy")}
            </sl-button>
          </div>
        </form>
      </section>
    `;
  }

  private renderDeleteDialog() {
    const target = this.deleteTarget;
    return html`
      <btrix-dialog
        label=${msg("Delete Storage Bucket")}
        ?open=${target !== null}
        @sl-after-hide=${() => {
          if (this.deleteTarget && !this.isDeleting) {
            this.closeDeleteDialog();
          }
        }}
      >
        ${
          target
            ? html`
              <div class="space-y-3 text-sm text-neutral-700">
                ${
                  this.deleteError
                    ? html`<btrix-alert variant="danger"
                      >${this.deleteError}</btrix-alert
                    >`
                    : nothing
                }
                <p>
                  ${msg(
                    str`Are you sure you want to delete bucket "${target.name}" (${target.id})?`,
                  )}
                </p>
                <p class="text-xs text-neutral-500">
                  ${msg(
                    "Only the Star Dream bucket configuration is removed; existing objects in the remote S3 bucket are not modified.",
                  )}
                </p>
              </div>
            `
            : nothing
        }
        <div slot="footer" class="flex justify-end gap-2">
          <sl-button
            size="small"
            autofocus
            ?disabled=${this.isDeleting}
            @click=${this.closeDeleteDialog}
          >
            ${msg("Cancel")}
          </sl-button>
          <sl-button
            size="small"
            variant="danger"
            ?loading=${this.isDeleting}
            ?disabled=${this.isDeleting}
            @click=${() => void this.onConfirmDelete()}
          >
            ${msg("Delete Bucket")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  render() {
    if (!this.userInfo?.isSuperAdmin) {
      return;
    }

    return html`
      <btrix-document-title
        title=${msg("Storage Management – Admin")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="storage"></btrix-sd-admin-tabs>

      <div class="border-b border-neutral-200 bg-white">
        <header
          class="mx-auto box-border flex w-full max-w-screen-desktop flex-wrap items-center justify-between gap-3 px-3 py-4 md:py-6"
        >
          <h1 class="text-xl font-semibold text-neutral-900">
            ${msg("Storage Management")}
          </h1>
          <sl-button variant="primary" size="small" @click=${
            this.openAddDialog
          }>
            <sl-icon slot="prefix" name="plus-lg"></sl-icon>
            ${msg("Add Bucket")}
          </sl-button>
        </header>
      </div>

      <main
        class="mx-auto box-border w-full max-w-screen-desktop space-y-6 px-3 py-6"
      >
        ${this.renderCapacitySection()}
        ${this.renderBucketsSection()}
        ${this.renderOrgPolicySection()}

        <section aria-labelledby="sd-storage-ops-heading" class="space-y-3">
          <h2
            id="sd-storage-ops-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Storage Operations & Integrity")}
          </h2>
          <btrix-sd-storage-ops-panel
            .storages=${this.storages}
            .orgs=${this.orgs}
            .failedChecksStorageId=${this.failedChecksStorageId}
            .failedChecksDrawerOpen=${this.failedChecksDrawerOpen}
            @btrix-storage-ops-updated=${() => void this.fetchStorages()}
            @btrix-failed-checks-open=${(
              e: CustomEvent<{ storageId: string | null }>,
            ) => {
              this.failedChecksStorageId = e.detail.storageId ?? null;
              this.failedChecksDrawerOpen = true;
            }}
            @btrix-failed-checks-close=${() => {
              this.failedChecksDrawerOpen = false;
            }}
          ></btrix-sd-storage-ops-panel>
        </section>
      </main>

      <btrix-sd-storage-dialog
        .open=${this.dialogOpen}
        .storage=${this.editingStorage}
        @btrix-storage-saved=${() => void this.fetchStorages()}
        @btrix-dialog-close=${() => {
          this.dialogOpen = false;
          this.editingStorage = null;
        }}
      ></btrix-sd-storage-dialog>

      ${this.renderDeleteDialog()}
    `;
  }
}
