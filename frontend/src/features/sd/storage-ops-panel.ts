import { localized, msg } from "@lit/localize";
import type { SlInputEvent, SlSelectEvent } from "@shoelace-style/shoelace";
import { html, nothing, type PropertyValues } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import type { PageChangeEvent } from "@/components/ui/pagination";
import {
  buildStorageOpCreate,
  formatStorageBytes,
  type FileCheckKind,
  type FileCheckPage,
  type StorageBackendOut,
  type StorageOpOut,
  type StorageOpPage,
  type StorageOpState,
} from "@/features/sd/storage-form";
import { isApiError } from "@/utils/api";
import type { OrgData } from "@/utils/orgs";

const POLL_MS = 5000;

function canMigrateTo(bucket: StorageBackendOut, source: string) {
  return (
    bucket.role === "pool" &&
    bucket.status === "active" &&
    bucket.health !== "failed" &&
    bucket.id !== source
  );
}

@customElement("btrix-sd-storage-ops-panel")
@localized()
export class SdStorageOpsPanel extends BtrixElement {
  @property({ type: Array })
  storages: StorageBackendOut[] = [];

  @property({ type: Array })
  orgs: OrgData[] = [];

  @property({ type: String })
  failedChecksStorageId: string | null = null;

  @property({ type: Boolean })
  failedChecksDrawerOpen = false;

  // Migration form state
  @state()
  private migrateSource = "";

  @state()
  private migrateTarget = "";

  @state()
  private migrateOrgId = "";

  @state()
  private migrateDeleteDays = "";

  @state()
  private isStartingMigrate = false;

  // Verify form state
  @state()
  private verifySource = "";

  @state()
  private verifyKind: FileCheckKind = "quick";

  @state()
  private verifyOrgId = "";

  @state()
  private isStartingVerify = false;

  // Jobs list state
  @state()
  private filterState: StorageOpState | "" = "";

  @state()
  private filterStorageId = "";

  @state()
  private opsPage = 1;

  @state()
  private opsData: StorageOpPage | null = null;

  @state()
  private isLoadingOps = false;

  @state()
  private actionInFlightId: string | null = null;

  @state()
  private inspectedOp: StorageOpOut | null = null;

  // Failed checks drawer state
  @state()
  private failedChecksPage = 1;

  @state()
  private failedChecksData: FileCheckPage | null = null;

  @state()
  private isLoadingFailedChecks = false;

  @state()
  private failedChecksError: string | null = null;

  private pollTimer: number | null = null;
  private opsRequest = 0;
  private checksRequest = 0;

  connectedCallback() {
    super.connectedCallback();
    document.addEventListener("visibilitychange", this.onVisibilityChange);
    void this.fetchOps();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    this.opsRequest++;
    this.checksRequest++;
    this.clearPollTimer();
  }

  private get validTarget() {
    return this.storages.some(
      (s) => s.id === this.migrateTarget && canMigrateTo(s, this.migrateSource),
    );
  }

  protected willUpdate(changedProperties: PropertyValues<this>) {
    if (changedProperties.has("storages")) {
      const poolIds = this.storages
        .filter((s) => s.role === "pool")
        .map((s) => s.id);
      if (this.migrateSource && !poolIds.includes(this.migrateSource)) {
        this.migrateSource = "";
        this.migrateTarget = "";
      }
      // A refresh must never redirect a migration to a different bucket.
      if (!this.validTarget) {
        this.migrateTarget = "";
      }
      if (!this.storages.some((s) => s.id === this.verifySource)) {
        this.verifySource = this.storages[0]?.id ?? "";
      }
    }

    if (
      changedProperties.has("failedChecksDrawerOpen") ||
      changedProperties.has("failedChecksStorageId")
    ) {
      this.checksRequest++;
      this.failedChecksData = null;
      this.failedChecksError = null;
      this.isLoadingFailedChecks = false;
      this.failedChecksPage = 1;
      if (this.failedChecksDrawerOpen && this.failedChecksStorageId) {
        void this.fetchFailedChecks();
      }
    }
  }

  private readonly onVisibilityChange = () => {
    if (document.hidden) {
      this.clearPollTimer();
    } else {
      this.schedulePollIfActive();
    }
  };

  private clearPollTimer() {
    if (this.pollTimer !== null) {
      window.clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private schedulePollIfActive() {
    this.clearPollTimer();
    if (document.hidden || !this.isConnected) {
      return;
    }
    const hasActive = this.opsData?.items.some(
      (op) =>
        op.state === "queued" ||
        op.state === "running" ||
        op.state === "paused",
    );
    if (hasActive) {
      this.pollTimer = window.setTimeout(() => {
        void this.fetchOps({ silent: true });
      }, POLL_MS);
    }
  }

  private formatError(err: unknown): string {
    const code = isApiError(err)
      ? typeof err.errorCode === "string"
        ? err.errorCode
        : err.message
      : err instanceof Error
      ? err.message
      : "";
    switch (code) {
      case "storage_not_found":
        return msg("Selected storage bucket was not found.");
      case "org_not_found":
        return msg("Selected organization was not found.");
      case "storage_source_required":
        return msg("Please select a source bucket.");
      case "storage_op_target_required":
        return msg("Please select a target bucket.");
      case "storage_op_same_storage":
        return msg("Source and target buckets must be different.");
      case "storage_op_kind_required":
        return msg("Please select a verification kind.");
      case "storage_op_target_not_allowed":
        return msg("Verification jobs do not accept a target bucket.");
      case "storage_op_replica_source":
        return msg("Replica buckets cannot be the source of a migration.");
      case "storage_target_not_writable":
        return msg("Target bucket must be an active, non-failed pool bucket.");
      case "storage_op_conflict":
        return msg(
          "An active job of this type already exists for this bucket.",
        );
      case "storage_op_bad_state":
        return msg("This action is not valid in the job's current state.");
      case "storage_op_invalid_delete_days":
        return msg("Delete source delay must be an integer from 0 to 365.");
      default:
        return code || msg("Request failed.");
    }
  }

  public async fetchOps(options?: { silent?: boolean }) {
    if (!this.isConnected) return;
    const request = ++this.opsRequest;
    this.clearPollTimer();
    if (!options?.silent) {
      this.isLoadingOps = true;
    }
    try {
      const params = new URLSearchParams({
        page: String(this.opsPage),
        pageSize: "20",
      });
      if (this.filterState) {
        params.set("state", this.filterState);
      }
      if (this.filterStorageId) {
        params.set("storageId", this.filterStorageId);
      }
      const data = await this.api.fetch<StorageOpPage>(
        `/sd/storage-ops?${params.toString()}`,
      );
      if (request !== this.opsRequest) return;
      const finished = this.opsData?.items.some(
        (op) =>
          (op.state === "queued" || op.state === "running") &&
          !data.items.some(
            (next) =>
              next.id === op.id &&
              (next.state === "queued" || next.state === "running"),
          ),
      );
      this.opsData = data;
      if (finished) {
        this.dispatchEvent(
          new CustomEvent("btrix-storage-ops-updated", {
            bubbles: true,
            composed: true,
          }),
        );
      }
    } catch (err) {
      if (request === this.opsRequest && !options?.silent) {
        this.notify.toast({
          message: this.formatError(err),
          variant: "danger",
        });
      }
    } finally {
      if (request === this.opsRequest) {
        this.isLoadingOps = false;
        this.schedulePollIfActive();
      }
    }
  }

  public async fetchFailedChecks() {
    const request = ++this.checksRequest;
    this.failedChecksData = null;
    this.failedChecksError = null;
    if (!this.failedChecksStorageId || !this.failedChecksDrawerOpen) return;
    this.isLoadingFailedChecks = true;
    try {
      const params = new URLSearchParams({
        page: String(this.failedChecksPage),
        pageSize: "50",
      });
      const data = await this.api.fetch<FileCheckPage>(
        `/sd/storages/${encodeURIComponent(
          this.failedChecksStorageId,
        )}/failed-checks?${params.toString()}`,
      );
      if (request === this.checksRequest) this.failedChecksData = data;
    } catch (err) {
      if (request !== this.checksRequest) return;
      this.failedChecksError = this.formatError(err);
    } finally {
      if (request === this.checksRequest) this.isLoadingFailedChecks = false;
    }
  }

  private async showNewJob() {
    this.filterState = "";
    this.filterStorageId = "";
    this.opsPage = 1;
    await this.fetchOps();
  }

  private async onStartMigration(e: SubmitEvent) {
    e.preventDefault();
    if (this.isStartingMigrate) return;
    let payload;
    try {
      if (!this.validTarget) {
        throw new Error("storage_target_not_writable");
      }
      const days =
        this.migrateDeleteDays.trim() === ""
          ? null
          : Number(this.migrateDeleteDays.trim());
      payload = buildStorageOpCreate({
        type: "migrate",
        source: this.migrateSource,
        target: this.migrateTarget,
        orgId: this.migrateOrgId || null,
        deleteSourceAfterDays: days,
      });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
      return;
    }

    this.isStartingMigrate = true;
    try {
      await this.api.fetch<StorageOpOut>("/sd/storage-ops", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      this.notify.toast({
        message: msg("Migration job queued."),
        variant: "success",
      });
      await this.showNewJob();
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.isStartingMigrate = false;
    }
  }

  private async onStartVerify(e: SubmitEvent) {
    e.preventDefault();
    if (this.isStartingVerify) return;
    let payload;
    try {
      payload = buildStorageOpCreate({
        type: "verify",
        source: this.verifySource,
        kind: this.verifyKind,
        orgId: this.verifyOrgId || null,
      });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
      return;
    }

    this.isStartingVerify = true;
    try {
      await this.api.fetch<StorageOpOut>("/sd/storage-ops", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      this.notify.toast({
        message: msg("Verification job queued."),
        variant: "success",
      });
      await this.showNewJob();
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.isStartingVerify = false;
    }
  }

  private async onOpAction(
    opId: string,
    action: "pause" | "resume" | "cancel",
  ) {
    this.actionInFlightId = opId;
    try {
      await this.api.fetch<StorageOpOut>(
        `/sd/storage-ops/${encodeURIComponent(opId)}/${action}`,
        { method: "POST" },
      );
      await this.fetchOps({ silent: true });
      this.dispatchEvent(
        new CustomEvent("btrix-storage-ops-updated", {
          bubbles: true,
          composed: true,
        }),
      );
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.actionInFlightId = null;
    }
  }

  private stateBadgeVariant(
    st: StorageOpState,
  ): "neutral" | "primary" | "warning" | "success" | "danger" {
    switch (st) {
      case "queued":
        return "neutral";
      case "running":
        return "primary";
      case "paused":
        return "warning";
      case "complete":
        return "success";
      case "failed":
        return "danger";
      case "canceled":
      default:
        return "neutral";
    }
  }

  private stateLabel(st: StorageOpState): string {
    switch (st) {
      case "queued":
        return msg("Queued");
      case "running":
        return msg("Running");
      case "paused":
        return msg("Paused");
      case "complete":
        return msg("Complete");
      case "failed":
        return msg("Failed");
      case "canceled":
        return msg("Canceled");
      default:
        return st;
    }
  }

  private blockedReasonLabel(reason: string): string {
    switch (reason) {
      case "source_unavailable":
        return msg("Source unavailable");
      case "source_failed":
        return msg("Source health failed");
      case "target_unavailable":
        return msg("Target unavailable");
      default:
        return reason;
    }
  }

  private orgLabel(orgId: string | null): string | null {
    if (!orgId) {
      return null;
    }
    return this.orgs.find((o) => o.id === orgId)?.name || orgId;
  }

  private closeFailedChecksDrawer() {
    this.dispatchEvent(
      new CustomEvent("btrix-failed-checks-close", {
        bubbles: true,
        composed: true,
      }),
    );
  }

  private renderForms() {
    const poolStorages = this.storages.filter((s) => s.role === "pool");
    const targetStorages = poolStorages.filter((s) =>
      canMigrateTo(s, this.migrateSource),
    );

    return html`
      <div class="grid gap-6 lg:grid-cols-2">
        <form
          class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
          @submit=${this.onStartMigration}
        >
          <h3 class="mb-3 text-base font-medium text-neutral-900">
            ${msg("Migrate Files Between Buckets")}
          </h3>
          <div class="grid gap-3">
            <div class="grid gap-3 sm:grid-cols-2">
              <sl-select
                label=${msg("Source Bucket")}
                size="small"
                hoist
                required
                .value=${this.migrateSource}
                @sl-change=${(e: SlSelectEvent) => {
                  this.migrateSource = (e.target as HTMLSelectElement).value;
                  if (this.migrateTarget === this.migrateSource) {
                    this.migrateTarget = "";
                  }
                }}
              >
                ${poolStorages.map(
                  (s) =>
                    html`<sl-option value=${s.id}>${s.name} (${s.id})</sl-option>`,
                )}
              </sl-select>

              <sl-select
                label=${msg("Target Bucket")}
                size="small"
                hoist
                required
                .value=${this.migrateTarget}
                @sl-change=${(e: SlSelectEvent) => {
                  this.migrateTarget = (e.target as HTMLSelectElement).value;
                }}
              >
                ${targetStorages.map(
                  (s) =>
                    html`<sl-option value=${s.id}>${s.name} (${s.id})</sl-option>`,
                )}
              </sl-select>
            </div>

            <div class="grid gap-3 sm:grid-cols-2">
              <sl-select
                label=${msg("Organization (Optional)")}
                size="small"
                hoist
                clearable
                placeholder=${msg("All organizations")}
                .value=${this.migrateOrgId}
                @sl-change=${(e: SlSelectEvent) => {
                  this.migrateOrgId = (e.target as HTMLSelectElement).value;
                }}
              >
                <sl-option value="">${msg("All organizations")}</sl-option>
                ${this.orgs.map(
                  (org) =>
                    html`<sl-option value=${org.id}>${org.name}</sl-option>`,
                )}
              </sl-select>

              <sl-input
                label=${msg("Delete Source After (Days)")}
                size="small"
                type="number"
                min="0"
                max="365"
                step="1"
                placeholder=${msg("System default")}
                .value=${this.migrateDeleteDays}
                @sl-input=${(e: SlInputEvent) => {
                  this.migrateDeleteDays = (e.target as HTMLInputElement).value;
                }}
              ></sl-input>
            </div>

            <div class="flex justify-end">
              <sl-button
                type="submit"
                variant="primary"
                size="small"
                ?loading=${this.isStartingMigrate}
                ?disabled=${
                  this.isStartingMigrate ||
                  poolStorages.length < 2 ||
                  !this.migrateSource ||
                  !this.migrateTarget
                }
              >
                <sl-icon slot="prefix" name="arrow-left-right"></sl-icon>
                ${msg("Start Migration")}
              </sl-button>
            </div>
          </div>
        </form>

        <form
          class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
          @submit=${this.onStartVerify}
        >
          <h3 class="mb-3 text-base font-medium text-neutral-900">
            ${msg("Verify Bucket Integrity")}
          </h3>
          <div class="grid gap-3">
            <div class="grid gap-3 sm:grid-cols-2">
              <sl-select
                label=${msg("Bucket")}
                size="small"
                hoist
                required
                .value=${this.verifySource}
                @sl-change=${(e: SlSelectEvent) => {
                  this.verifySource = (e.target as HTMLSelectElement).value;
                }}
              >
                ${this.storages.map(
                  (s) =>
                    html`<sl-option value=${s.id}>${s.name} (${s.id})</sl-option>`,
                )}
              </sl-select>

              <sl-select
                label=${msg("Verification Kind")}
                size="small"
                hoist
                required
                .value=${this.verifyKind}
                @sl-change=${(e: SlSelectEvent) => {
                  this.verifyKind = (e.target as HTMLSelectElement)
                    .value as FileCheckKind;
                }}
              >
                <sl-option value="quick">${msg("Quick (HEAD size)")}</sl-option>
                <sl-option value="deep"
                  >${msg("Deep (SHA-256 & WACZ)")}</sl-option
                >
              </sl-select>
            </div>

            <sl-select
              label=${msg("Organization (Optional)")}
              size="small"
              hoist
              clearable
              placeholder=${msg("All organizations")}
              .value=${this.verifyOrgId}
              @sl-change=${(e: SlSelectEvent) => {
                this.verifyOrgId = (e.target as HTMLSelectElement).value;
              }}
            >
              <sl-option value="">${msg("All organizations")}</sl-option>
              ${this.orgs.map(
                (org) =>
                  html`<sl-option value=${org.id}>${org.name}</sl-option>`,
              )}
            </sl-select>

            <div class="flex justify-end">
              <sl-button
                type="submit"
                variant="primary"
                size="small"
                ?loading=${this.isStartingVerify}
                ?disabled=${this.isStartingVerify || !this.verifySource}
              >
                <sl-icon slot="prefix" name="shield-check"></sl-icon>
                ${msg("Start Verification")}
              </sl-button>
            </div>
          </div>
        </form>
      </div>
    `;
  }

  private renderOpsTable() {
    const items = this.opsData?.items ?? [];
    return html`
      <div class="rounded-lg border border-neutral-200 bg-white shadow-sm">
        <div
          class="flex flex-wrap items-center justify-between gap-3 border-b border-neutral-200 p-4"
        >
          <h3 class="text-base font-medium text-neutral-900">
            ${msg("Storage Jobs")}
          </h3>
          <div class="flex flex-wrap items-center gap-2">
            <sl-select
              size="small"
              class="w-40"
              hoist
              placeholder=${msg("All states")}
              .value=${this.filterState}
              @sl-change=${(e: SlSelectEvent) => {
                this.filterState = (e.target as HTMLSelectElement).value as
                  | StorageOpState
                  | "";
                this.opsPage = 1;
                void this.fetchOps();
              }}
            >
              <sl-option value="">${msg("All states")}</sl-option>
              <sl-option value="queued">${msg("Queued")}</sl-option>
              <sl-option value="running">${msg("Running")}</sl-option>
              <sl-option value="paused">${msg("Paused")}</sl-option>
              <sl-option value="complete">${msg("Complete")}</sl-option>
              <sl-option value="failed">${msg("Failed")}</sl-option>
              <sl-option value="canceled">${msg("Canceled")}</sl-option>
            </sl-select>

            <sl-select
              size="small"
              class="w-44"
              hoist
              placeholder=${msg("All buckets")}
              .value=${this.filterStorageId}
              @sl-change=${(e: SlSelectEvent) => {
                this.filterStorageId = (e.target as HTMLSelectElement).value;
                this.opsPage = 1;
                void this.fetchOps();
              }}
            >
              <sl-option value="">${msg("All buckets")}</sl-option>
              ${this.storages.map(
                (s) => html`<sl-option value=${s.id}>${s.name}</sl-option>`,
              )}
            </sl-select>

            <sl-button
              size="small"
              ?loading=${this.isLoadingOps}
              @click=${() => void this.fetchOps()}
            >
              <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
              ${msg("Refresh")}
            </sl-button>

            <sl-button
              size="small"
              @click=${() => {
                const targetId =
                  this.failedChecksStorageId || this.storages[0]?.id || null;
                this.dispatchEvent(
                  new CustomEvent("btrix-failed-checks-open", {
                    detail: { storageId: targetId },
                    bubbles: true,
                    composed: true,
                  }),
                );
              }}
              ?disabled=${this.storages.length === 0}
            >
              <sl-icon slot="prefix" name="exclamation-triangle"></sl-icon>
              ${msg("Failed Checks")}
            </sl-button>
          </div>
        </div>

        <div
          tabindex="0"
          role="region"
          aria-label=${msg("Storage Jobs")}
          class="overflow-x-auto"
        >
          ${
            items.length === 0
              ? html`
                <p class="p-6 text-center text-sm text-neutral-500">
                  ${
                    this.isLoadingOps
                      ? msg("Loading storage jobs...")
                      : msg("No storage jobs found.")
                  }
                </p>
              `
              : html`
                <table class="w-full border-collapse text-left text-sm">
                  <thead
                    class="border-b border-neutral-200 bg-neutral-50 text-xs uppercase text-neutral-500"
                  >
                    <tr>
                      <th class="px-4 py-2.5 font-medium">${msg("Job")}</th>
                      <th class="px-4 py-2.5 font-medium">${msg("Buckets")}</th>
                      <th class="px-4 py-2.5 font-medium">${msg("Status")}</th>
                      <th class="px-4 py-2.5 font-medium">
                        ${msg("Progress")}
                      </th>
                      <th class="px-4 py-2.5 font-medium">${msg("Created")}</th>
                      <th class="px-4 py-2.5 text-right font-medium">
                        ${msg("Actions")}
                      </th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-neutral-100">
                    ${items.map((op) => this.renderOpRow(op))}
                  </tbody>
                </table>
              `
          }
        </div>

        ${
          this.opsData && this.opsData.total > this.opsData.pageSize
            ? html`
              <div class="flex justify-center border-t border-neutral-200 p-3">
                <btrix-pagination
                  disablePersist
                  page=${this.opsData.page}
                  totalCount=${this.opsData.total}
                  size=${this.opsData.pageSize}
                  @page-change=${(e: PageChangeEvent) => {
                    this.opsPage = e.detail.page;
                    void this.fetchOps();
                  }}
                ></btrix-pagination>
              </div>
            `
            : nothing
        }
      </div>
    `;
  }

  private renderOpRow(op: StorageOpOut) {
    const canPause = op.state === "queued" || op.state === "running";
    const canResume = op.state === "paused";
    const canCancel =
      op.state === "queued" || op.state === "running" || op.state === "paused";
    const isBusy = this.actionInFlightId === op.id;
    const processed = op.counts.done + op.counts.failed + op.counts.skipped;
    const pct =
      op.counts.total > 0
        ? Math.min(100, Math.round((processed / op.counts.total) * 100))
        : 0;
    const orgName = this.orgLabel(op.orgId);

    return html`
      <tr class="hover:bg-neutral-50">
        <td class="whitespace-nowrap px-4 py-3 align-top">
          <div class="font-medium text-neutral-900">
            ${
              op.type === "migrate"
                ? msg("Migration")
                : op.kind === "deep"
                ? msg("Deep Verify")
                : msg("Quick Verify")
            }
          </div>
          <div class="text-xs text-neutral-500">
            ${op.trigger === "schedule" ? msg("Scheduled") : msg("Manual")}
            ${op.createdBy ? ` · ${op.createdBy}` : ""}
          </div>
        </td>

        <td class="px-4 py-3 align-top">
          <div class="font-mono text-xs text-neutral-800">
            ${op.source}${op.target ? ` -> ${op.target}` : ""}
          </div>
          ${
            orgName
              ? html`<div class="text-xs text-neutral-500">${orgName}</div>`
              : nothing
          }
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top">
          <btrix-badge variant=${this.stateBadgeVariant(op.state)} outline>
            ${this.stateLabel(op.state)}
          </btrix-badge>
          ${
            op.blockedReason
              ? html`
                <div class="mt-1">
                  <btrix-badge variant="warning">
                    ${this.blockedReasonLabel(op.blockedReason)}
                  </btrix-badge>
                </div>
              `
              : nothing
          }
        </td>

        <td class="min-w-48 px-4 py-3 align-top">
          <div class="text-xs text-neutral-700">
            ${op.counts.done} / ${op.counts.total}
            ${
              op.counts.failed > 0
                ? html`<span class="text-danger-600">
                  · ${op.counts.failed} ${msg("failed")}</span
                >`
                : nothing
            }
            ${
              op.counts.skipped > 0
                ? html`<span class="text-neutral-500">
                  · ${op.counts.skipped} ${msg("skipped")}</span
                >`
                : nothing
            }
          </div>
          ${
            op.counts.total > 0
              ? html`<sl-progress-bar
                value=${pct}
                class="mt-1 [--height:6px]"
              ></sl-progress-bar>`
              : nothing
          }
          <div class="mt-1 text-xs text-neutral-500">
            ${formatStorageBytes(op.counts.bytes)}
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-600">
          <div>${this.localize.date(op.created)}</div>
          ${
            op.finished
              ? html`<div class="text-neutral-400">
                ${this.localize.date(op.finished)}
              </div>`
              : nothing
          }
        </td>

        <td class="whitespace-nowrap px-4 py-3 text-right align-top">
          <div class="inline-flex items-center gap-1">
            ${
              canPause
                ? html`
                  <sl-button
                    size="small"
                    ?disabled=${isBusy}
                    @click=${() => void this.onOpAction(op.id, "pause")}
                  >
                    ${msg("Pause")}
                  </sl-button>
                `
                : nothing
            }
            ${
              canResume
                ? html`
                  <sl-button
                    size="small"
                    ?disabled=${isBusy}
                    @click=${() => void this.onOpAction(op.id, "resume")}
                  >
                    ${msg("Resume")}
                  </sl-button>
                `
                : nothing
            }
            ${
              canCancel
                ? html`
                  <sl-button
                    size="small"
                    variant="danger"
                    outline
                    ?disabled=${isBusy}
                    @click=${() => void this.onOpAction(op.id, "cancel")}
                  >
                    ${msg("Cancel")}
                  </sl-button>
                `
                : nothing
            }
            ${
              op.errors.length > 0
                ? html`
                  <sl-button
                    size="small"
                    @click=${() => {
                      this.inspectedOp = op;
                    }}
                  >
                    ${msg("Errors")} (${op.errors.length})
                  </sl-button>
                `
                : nothing
            }
          </div>
        </td>
      </tr>
    `;
  }

  private renderOpErrorsDialog() {
    const op = this.inspectedOp;
    return html`
      <btrix-dialog
        class="[--width:48rem]"
        label=${msg("Job Errors")}
        ?open=${op !== null}
        @sl-after-hide=${() => {
          this.inspectedOp = null;
        }}
      >
        ${
          op
            ? html`
              <div class="space-y-3">
                ${
                  op.blockedReason
                    ? html`
                      <btrix-alert variant="warning">
                        ${this.blockedReasonLabel(op.blockedReason)}
                      </btrix-alert>
                    `
                    : nothing
                }
                <div class="max-h-96 overflow-y-auto">
                  <table class="w-full border-collapse text-left text-xs">
                    <thead class="border-b bg-neutral-50 text-neutral-500">
                      <tr>
                        <th class="px-3 py-2 font-medium">${msg("File")}</th>
                        <th class="px-3 py-2 font-medium">${msg("Error")}</th>
                        <th class="px-3 py-2 font-medium">${msg("Time")}</th>
                      </tr>
                    </thead>
                    <tbody class="divide-y">
                      ${op.errors.map(
                        (item) => html`
                          <tr>
                            <td class="break-all px-3 py-2 font-mono">
                              ${item.filename}
                            </td>
                            <td class="px-3 py-2 font-mono text-danger-600">
                              ${item.error}
                            </td>
                            <td class="whitespace-nowrap px-3 py-2 text-neutral-500">
                              ${this.localize.date(item.at)}
                            </td>
                          </tr>
                        `,
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            `
            : nothing
        }
        <div slot="footer" class="flex justify-end">
          <sl-button
            size="small"
            @click=${() => {
              this.inspectedOp = null;
            }}
          >
            ${msg("Close")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  private renderFailedChecksDrawer() {
    const items = this.failedChecksData?.items ?? [];
    return html`
      <sl-drawer
        label=${msg("Failed Integrity Checks")}
        class="[--size:52rem]"
        ?open=${this.failedChecksDrawerOpen}
        @sl-after-hide=${(event: Event) => {
          if (
            event.target === event.currentTarget &&
            this.failedChecksDrawerOpen
          ) {
            this.closeFailedChecksDrawer();
          }
        }}
      >
        <div class="space-y-4">
          <div class="flex flex-wrap items-end justify-between gap-2">
            <sl-select
              label=${msg("Bucket")}
              size="small"
              class="min-w-60"
              hoist
              .value=${this.failedChecksStorageId ?? ""}
              @sl-change=${(e: SlSelectEvent) => {
                const value = (e.target as HTMLSelectElement).value;
                this.failedChecksPage = 1;
                this.dispatchEvent(
                  new CustomEvent("btrix-failed-checks-open", {
                    detail: { storageId: value },
                    bubbles: true,
                    composed: true,
                  }),
                );
              }}
            >
              ${this.storages.map(
                (s) =>
                  html`<sl-option value=${s.id}>${s.name} (${s.id})</sl-option>`,
              )}
            </sl-select>

            <sl-button
              size="small"
              ?loading=${this.isLoadingFailedChecks}
              @click=${() => void this.fetchFailedChecks()}
            >
              <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
              ${msg("Refresh")}
            </sl-button>
          </div>

          ${
            this.failedChecksError
              ? html`<btrix-alert variant="danger">${this.failedChecksError}</btrix-alert>`
              : items.length === 0
              ? html`
                <p class="rounded border border-dashed p-6 text-center text-sm text-neutral-500">
                  ${
                    this.isLoadingFailedChecks
                      ? msg("Loading failed checks...")
                      : msg("No failed checks recorded for this bucket.")
                  }
                </p>
              `
              : html`
                <div
                  tabindex="0"
                  role="region"
                  aria-label=${msg("Failed Integrity Checks")}
                  class="overflow-x-auto rounded border border-neutral-200"
                >
                  <table class="w-full border-collapse text-left text-xs">
                    <thead class="border-b bg-neutral-50 text-neutral-500">
                      <tr>
                        <th class="px-3 py-2 font-medium">${msg("File")}</th>
                        <th class="px-3 py-2 font-medium">${msg("Kind")}</th>
                        <th class="px-3 py-2 font-medium">${msg("Error")}</th>
                        <th class="px-3 py-2 font-medium">${msg("Size")}</th>
                        <th class="px-3 py-2 font-medium">
                          ${msg("Checked")}
                        </th>
                      </tr>
                    </thead>
                    <tbody class="divide-y">
                      ${items.map(
                        (check) => html`
                          <tr>
                            <td class="break-all px-3 py-2 font-mono">
                              ${check.filename}
                            </td>
                            <td class="whitespace-nowrap px-3 py-2">
                              ${
                                check.kind === "deep"
                                  ? msg("Deep")
                                  : msg("Quick")
                              }
                            </td>
                            <td class="px-3 py-2 font-mono text-danger-600">
                              ${check.error ?? "-"}
                            </td>
                            <td class="whitespace-nowrap px-3 py-2">
                              ${
                                check.size !== null
                                  ? formatStorageBytes(check.size)
                                  : "-"
                              }
                            </td>
                            <td class="whitespace-nowrap px-3 py-2 text-neutral-500">
                              ${this.localize.date(check.checkedAt)}
                            </td>
                          </tr>
                        `,
                      )}
                    </tbody>
                  </table>
                </div>
              `
          }
          ${
            this.failedChecksData &&
            this.failedChecksData.total > this.failedChecksData.pageSize
              ? html`
                <div class="flex justify-center pt-2">
                  <btrix-pagination
                    disablePersist
                    page=${this.failedChecksData.page}
                    totalCount=${this.failedChecksData.total}
                    size=${this.failedChecksData.pageSize}
                    @page-change=${(e: PageChangeEvent) => {
                      this.failedChecksPage = e.detail.page;
                      void this.fetchFailedChecks();
                    }}
                  ></btrix-pagination>
                </div>
              `
              : nothing
          }
        </div>

        <div slot="footer" class="flex justify-end">
          <sl-button size="small" @click=${this.closeFailedChecksDrawer}>
            ${msg("Close")}
          </sl-button>
        </div>
      </sl-drawer>
    `;
  }

  render() {
    return html`
      <div class="grid gap-6">
        ${this.renderForms()} ${this.renderOpsTable()}
        ${this.renderOpErrorsDialog()} ${this.renderFailedChecksDrawer()}
      </div>
    `;
  }
}
