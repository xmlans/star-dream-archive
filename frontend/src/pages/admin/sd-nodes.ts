import { localized, msg, str } from "@lit/localize";
import type { SlInputEvent, SlSwitch } from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import needLogin from "@/decorators/needLogin";
import {
  buildNodeComposeSnippet,
  canDeleteNode,
  DEFAULT_OFFLINE_AFTER_SECONDS,
  formatCpuLoad,
  formatDiskUsage,
  formatMemoryUsage,
  formatNodeLabels,
  getNodeActiveTaskCount,
  getNodeActiveTaskIds,
  isNodeOnline,
  NODE_MAX_SLOTS,
  parseLabelsInput,
  validateNodeCreate,
  validateNodeUpdate,
  type NodeCreateIn,
  type NodeCreateOut,
  type NodeOut,
  type NodeRotateOut,
  type NodeUpdateIn,
} from "@/features/sd/nodes-helpers";
import { isApiError } from "@/utils/api";

import "@/features/sd/admin-tabs";

const POLL_MS = 15000;

interface NodeCredentialsModalState {
  title: string;
  nodeName: string;
  registrationCode: string;
  expiresAt: string | null;
  snippet: string;
}

@customElement("btrix-sd-nodes")
@localized()
@needLogin
export class SdNodesPage extends BtrixElement {
  @state()
  private nodes: NodeOut[] = [];

  @state()
  private isLoading = false;

  @state()
  private loadError: string | null = null;

  @state()
  private busyNodeIds: Record<string, boolean> = {};

  // Create / Edit dialog state
  @state()
  private formDialogOpen = false;

  @state()
  private editingNode: NodeOut | null = null;

  @state()
  private formName = "";

  @state()
  private formSlots = "1";

  @state()
  private formLabels = "";

  @state()
  private formEnabled = true;

  @state()
  private formError: string | null = null;

  @state()
  private isSavingForm = false;

  // One-time registration code / snippet dialog state
  @state()
  private credentialsModal: NodeCredentialsModalState | null = null;

  // Rotate confirmation dialog state
  @state()
  private rotateTarget: NodeOut | null = null;

  @state()
  private rotateError: string | null = null;

  @state()
  private isRotating = false;

  // Revoke confirmation dialog state
  @state()
  private revokeTarget: NodeOut | null = null;

  @state()
  private revokeError: string | null = null;

  @state()
  private isRevoking = false;

  // Delete confirmation dialog state
  @state()
  private deleteTarget: NodeOut | null = null;

  @state()
  private deleteError: string | null = null;

  @state()
  private isDeleting = false;

  private pollTimer: number | null = null;

  connectedCallback() {
    super.connectedCallback();
    document.addEventListener("visibilitychange", this.onVisibilityChange);
    if (this.userInfo?.isSuperAdmin && this.nodes.length > 0) {
      this.schedulePoll();
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    this.clearPollTimer();
  }

  firstUpdated() {
    if (this.userInfo?.isSuperAdmin) {
      void this.fetchNodes();
    }
  }

  private readonly onVisibilityChange = () => {
    if (document.hidden) {
      this.clearPollTimer();
    } else if (this.userInfo?.isSuperAdmin) {
      void this.fetchNodes({ silent: true });
    }
  };

  private clearPollTimer() {
    if (this.pollTimer !== null) {
      window.clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private schedulePoll() {
    this.clearPollTimer();
    if (document.hidden) {
      return;
    }
    const hasActiveNodes = this.nodes.some((n) => !n.revokedAt);
    if (hasActiveNodes) {
      this.pollTimer = window.setTimeout(() => {
        void this.fetchNodes({ silent: true });
      }, POLL_MS);
    }
  }

  private async fetchNodes(options?: { silent?: boolean }) {
    if (!options?.silent) {
      this.isLoading = true;
    }
    this.loadError = null;
    try {
      const res = await this.api.fetch<NodeOut[] | { items: NodeOut[] }>(
        "/sd/nodes",
      );
      this.nodes = Array.isArray(res) ? res : res.items;
      this.schedulePoll();
    } catch (err) {
      const formatted = this.formatError(err);
      if (!options?.silent) {
        this.loadError = formatted;
      }
    } finally {
      this.isLoading = false;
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
      case "node_not_found":
        return msg("Crawler node was not found.");
      case "node_name_required":
        return msg("Node name is required.");
      case "node_name_too_long":
        return msg("Node name must be 100 characters or fewer.");
      case "node_invalid_slots":
        return msg("Total crawl slots must be an integer from 1 to 16.");
      case "node_invalid_labels":
        return msg(
          "Labels must be comma-separated key=value pairs with non-empty keys and values (e.g. region=us-east, tier=fast).",
        );
      case "node_revoked":
        return msg("This node has already been revoked.");
      case "node_not_revoked":
        return msg("Revoke the node before deleting it.");
      case "node_has_active_tasks":
        return msg(
          "Cannot delete a node while it still has active running tasks.",
        );
      case "not_allowed":
        return msg("Superuser privileges are required.");
      default:
        return code || msg("Request failed.");
    }
  }

  private setNodeBusy(nodeId: string, busy: boolean) {
    if (busy) {
      this.busyNodeIds = { ...this.busyNodeIds, [nodeId]: true };
    } else {
      const next = { ...this.busyNodeIds };
      delete next[nodeId];
      this.busyNodeIds = next;
    }
  }

  private isNodeBusy(nodeId: string): boolean {
    return Boolean(this.busyNodeIds[nodeId]);
  }

  private replaceNode(updated: NodeOut) {
    const exists = this.nodes.some((n) => n.id === updated.id);
    this.nodes = exists
      ? this.nodes.map((n) => (n.id === updated.id ? updated : n))
      : [updated, ...this.nodes];
  }

  private openCreateDialog() {
    this.editingNode = null;
    this.formName = "";
    this.formSlots = "1";
    this.formLabels = "";
    this.formEnabled = true;
    this.formError = null;
    this.formDialogOpen = true;
  }

  private openEditDialog(node: NodeOut) {
    this.editingNode = node;
    this.formName = node.name;
    this.formSlots = String(node.slotsTotal);
    this.formLabels = formatNodeLabels(node.labels);
    this.formEnabled = node.enabled;
    this.formError = null;
    this.formDialogOpen = true;
  }

  private closeFormDialog() {
    if (this.isSavingForm) {
      return;
    }
    this.formDialogOpen = false;
    this.editingNode = null;
    this.formError = null;
  }

  private parseSlotsInput(raw: string): number {
    const trimmed = raw.trim();
    if (!trimmed) {
      return Number.NaN;
    }
    return Number(trimmed);
  }

  private resolveSnippet(
    response: {
      registrationCode: string;
      composeSnippet?: string;
      envSnippet?: string;
    },
    node: Pick<NodeOut, "slotsTotal" | "labels">,
  ): string {
    if (response.composeSnippet?.trim()) {
      return response.composeSnippet.trim();
    }
    if (response.envSnippet?.trim()) {
      return response.envSnippet.trim();
    }
    const origin = window.location.origin || "https://archive.example.com";
    return buildNodeComposeSnippet({
      registrationCode: response.registrationCode,
      mainUrl: origin,
      slotsTotal: node.slotsTotal,
      region: node.labels.region,
    });
  }

  private async onSubmitForm(e: SubmitEvent) {
    e.preventDefault();
    this.formError = null;

    const slotsTotal = this.parseSlotsInput(this.formSlots);
    const errors = this.editingNode
      ? validateNodeUpdate({
          name: this.formName,
          slotsTotal,
          labelsRaw: this.formLabels,
        })
      : validateNodeCreate({
          name: this.formName,
          slotsTotal,
          labelsRaw: this.formLabels,
        });

    if (errors.length > 0) {
      this.formError = this.formatErrorCode(errors[0]);
      return;
    }

    let labels: Record<string, string>;
    try {
      labels = parseLabelsInput(this.formLabels);
    } catch (err) {
      this.formError = this.formatError(err);
      return;
    }

    this.isSavingForm = true;
    try {
      if (this.editingNode) {
        const payload: NodeUpdateIn = {
          name: this.formName.trim(),
          labels,
          slotsTotal,
          enabled: this.formEnabled,
        };
        const updated = await this.api.fetch<NodeOut>(
          `/sd/nodes/${encodeURIComponent(this.editingNode.id)}`,
          {
            method: "PATCH",
            body: JSON.stringify(payload),
          },
        );
        this.replaceNode(updated);
        this.formDialogOpen = false;
        this.editingNode = null;
        this.notify.toast({
          message: msg(str`Updated node "${updated.name}".`),
          variant: "success",
        });
      } else {
        const payload: NodeCreateIn = {
          name: this.formName.trim(),
          labels,
          slotsTotal,
          enabled: this.formEnabled,
        };
        const created = await this.api.fetch<NodeCreateOut>("/sd/nodes", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        const createdNode = created.node;
        this.replaceNode(createdNode);
        this.formDialogOpen = false;
        this.credentialsModal = {
          title: msg("Node Created — One-Time Registration Code"),
          nodeName: createdNode.name,
          registrationCode: created.registrationCode,
          expiresAt:
            createdNode.registrationExpiresAt ??
            created.expiresAt ??
            createdNode.registration?.expiresAt ??
            null,
          snippet: this.resolveSnippet(created, {
            slotsTotal: createdNode.slotsTotal,
            labels: createdNode.labels,
          }),
        };
        this.notify.toast({
          message: msg(str`Created crawler node "${payload.name}".`),
          variant: "success",
        });
      }
    } catch (err) {
      this.formError = this.formatError(err);
    } finally {
      this.isSavingForm = false;
    }
  }

  private openRotateDialog(node: NodeOut) {
    if (node.revokedAt) {
      return;
    }
    this.rotateTarget = node;
    this.rotateError = null;
  }

  private closeRotateDialog() {
    if (this.isRotating) {
      return;
    }
    this.rotateTarget = null;
    this.rotateError = null;
  }

  private async onConfirmRotate() {
    const target = this.rotateTarget;
    if (!target || this.isRotating) {
      return;
    }
    this.isRotating = true;
    this.rotateError = null;
    this.setNodeBusy(target.id, true);
    try {
      const res = await this.api.fetch<NodeRotateOut>(
        `/sd/nodes/${encodeURIComponent(target.id)}/rotate`,
        { method: "POST" },
      );
      if (res.node) {
        this.replaceNode(res.node);
      } else {
        void this.fetchNodes({ silent: true });
      }
      this.rotateTarget = null;
      this.credentialsModal = {
        title: msg("New One-Time Registration Code"),
        nodeName: res.node?.name ?? target.name,
        registrationCode: res.registrationCode,
        expiresAt:
          res.node?.registrationExpiresAt ?? res.expiresAt ??
          res.node?.registration?.expiresAt ?? null,
        snippet: this.resolveSnippet(res, res.node ?? target),
      };
      this.notify.toast({
        message: msg(str`Generated new registration code for "${target.name}".`),
        variant: "success",
      });
    } catch (err) {
      this.rotateError = this.formatError(err);
    } finally {
      this.isRotating = false;
      this.setNodeBusy(target.id, false);
    }
  }

  private openRevokeDialog(node: NodeOut) {
    if (node.revokedAt) {
      return;
    }
    this.revokeTarget = node;
    this.revokeError = null;
  }

  private closeRevokeDialog() {
    if (this.isRevoking) {
      return;
    }
    this.revokeTarget = null;
    this.revokeError = null;
  }

  private async onConfirmRevoke() {
    const target = this.revokeTarget;
    if (!target || this.isRevoking) {
      return;
    }
    this.isRevoking = true;
    this.revokeError = null;
    this.setNodeBusy(target.id, true);
    try {
      const updated = await this.api.fetch<NodeOut>(
        `/sd/nodes/${encodeURIComponent(target.id)}/revoke`,
        { method: "POST" },
      );
      if (updated.id) {
        this.replaceNode(updated);
      } else {
        await this.fetchNodes({ silent: true });
      }
      this.revokeTarget = null;
      this.notify.toast({
        message: msg(str`Revoked crawler node "${target.name}".`),
        variant: "warning",
      });
    } catch (err) {
      this.revokeError = this.formatError(err);
    } finally {
      this.isRevoking = false;
      this.setNodeBusy(target.id, false);
    }
  }

  private openDeleteDialog(node: NodeOut) {
    if (!canDeleteNode(node)) {
      return;
    }
    this.deleteTarget = node;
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
    this.setNodeBusy(target.id, true);
    try {
      await this.api.fetch<{ success: boolean }>(
        `/sd/nodes/${encodeURIComponent(target.id)}`,
        { method: "DELETE" },
      );
      this.nodes = this.nodes.filter((n) => n.id !== target.id);
      this.deleteTarget = null;
      this.notify.toast({
        message: msg(str`Deleted crawler node "${target.name}".`),
        variant: "success",
      });
    } catch (err) {
      this.deleteError = this.formatError(err);
    } finally {
      this.isDeleting = false;
      this.setNodeBusy(target.id, false);
    }
  }

  private nodeIsOnline(node: NodeOut): boolean {
    if (node.revokedAt) {
      return false;
    }
    if (typeof node.online === "boolean") {
      return node.online;
    }
    return isNodeOnline(node, DEFAULT_OFFLINE_AFTER_SECONDS);
  }

  private deleteDisabledReason(node: NodeOut): string {
    if (!node.revokedAt) {
      return msg("Revoke the node before deleting it.");
    }
    if (getNodeActiveTaskCount(node) > 0) {
      return msg("Cannot delete a node with active running tasks.");
    }
    return "";
  }

  private renderNodeRow(node: NodeOut) {
    const busy = this.isNodeBusy(node.id);
    const online = this.nodeIsOnline(node);
    const revoked = Boolean(node.revokedAt);
    const activeTaskIds = getNodeActiveTaskIds(node);
    const activeTaskCount = getNodeActiveTaskCount(node);
    const slotsUsed = Math.max(node.reported?.slotsUsed ?? 0, activeTaskCount);
    const labelEntries = Object.entries(node.labels).filter(([, value]) => value);
    const canDelete = canDeleteNode(node);
    const deleteReason = this.deleteDisabledReason(node);
    const pendingReg =
      !revoked && (node.registrationPending ??
        (node.registration && !node.registration.usedAt));

    return html`
      <tr class="hover:bg-neutral-50">
        <th
          scope="row"
          class="min-w-56 px-4 py-3 text-left align-top font-normal"
        >
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="font-medium text-neutral-900">${node.name}</span>
            ${revoked
              ? html`
                  <btrix-badge variant="danger" outline>
                    ${msg("Revoked")}
                  </btrix-badge>
                `
              : online
                ? html`
                    <btrix-badge variant="success" outline>
                      ${msg("Online")}
                    </btrix-badge>
                  `
                : html`
                    <btrix-badge variant="neutral" outline>
                      ${msg("Offline")}
                    </btrix-badge>
                  `}
            ${pendingReg
              ? html`
                  <btrix-badge variant="warning" outline>
                    ${msg("Pending Registration")}
                  </btrix-badge>
                `
              : nothing}
          </div>
          <div class="mt-0.5 font-mono text-xs text-neutral-500">
            ${node.id}
          </div>
          <div class="mt-1 space-y-0.5 text-xs text-neutral-500">
            <div>
              ${msg("Last seen")}:
              ${node.lastSeen
                ? this.localize.date(node.lastSeen)
                : msg("Never")}
            </div>
            ${node.lastIp
              ? html`<div class="font-mono">${msg("IP")}: ${node.lastIp}</div>`
              : nothing}
            ${node.tokenPrefix
              ? html`<div class="font-mono">
                  ${msg("Token")}: ${node.tokenPrefix}…
                </div>`
              : nothing}
          </div>
        </th>

        <td class="px-4 py-3 align-top">
          ${labelEntries.length > 0
            ? html`
                <div class="flex max-w-48 flex-wrap gap-1">
                  ${labelEntries.map(
                    ([k, v]) => html`
                      <btrix-badge
                        variant=${k === "region" ? "sky" : "neutral"}
                        outline
                      >
                        ${`${k}=${v}`}
                      </btrix-badge>
                    `,
                  )}
                </div>
              `
            : html`<span class="text-xs text-neutral-400">—</span>`}
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-700">
          <div class="space-y-1">
            <div>
              <span class="text-neutral-500">${msg("CPU")}:</span>
              <span class="font-mono">
                ${formatCpuLoad(
                  node.reported?.load1,
                  node.reported?.cpuCount,
                )}
              </span>
            </div>
            <div>
              <span class="text-neutral-500">${msg("Memory")}:</span>
              <span class="font-mono">
                ${formatMemoryUsage(
                  node.reported?.memTotal,
                  node.reported?.memAvailable,
                )}
              </span>
            </div>
            <div>
              <span class="text-neutral-500">${msg("Disk")}:</span>
              <span class="font-mono">
                ${formatDiskUsage(
                  node.reported?.diskTotal,
                  node.reported?.diskFree,
                )}
              </span>
            </div>
          </div>
        </td>

        <td class="px-4 py-3 align-top text-xs text-neutral-700">
          <div class="font-mono font-medium text-neutral-900">
            ${slotsUsed} / ${node.slotsTotal} ${msg("slots")}
          </div>
          <div class="mt-1 text-neutral-500">
            ${msg(str`Active tasks: ${activeTaskCount}`)}
          </div>
          ${activeTaskIds.length > 0
            ? html`
                <div class="mt-1 flex max-w-48 flex-wrap gap-1">
                  ${activeTaskIds.map(
                    (tid) => html`
                      <span
                        class="rounded bg-neutral-100 px-1.5 py-0.5 font-mono text-[11px] text-neutral-700"
                        title=${tid}
                      >
                        ${tid}
                      </span>
                    `,
                  )}
                </div>
              `
            : nothing}
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-700">
          <div class="space-y-1">
            <div>
              <span class="text-neutral-500">${msg("Agent")}:</span>
              <span class="font-mono">
                ${node.reported?.agentVersion || "—"}
              </span>
            </div>
            <div>
              <span class="text-neutral-500">${msg("Docker")}:</span>
              <span class="font-mono">
                ${node.reported?.dockerVersion || "—"}
              </span>
            </div>
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs">
          <div class="space-y-1">
            <div>
              ${node.enabled
                ? html`
                    <btrix-badge variant="success" outline>
                      ${msg("Enabled")}
                    </btrix-badge>
                  `
                : html`
                    <btrix-badge variant="warning" outline>
                      ${msg("Disabled")}
                    </btrix-badge>
                  `}
            </div>
            ${node.revokedAt
              ? html`
                  <div class="text-danger-600">
                    ${msg("Revoked")}: ${this.localize.date(node.revokedAt)}
                  </div>
                `
              : nothing}
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 text-right align-top">
          <div class="inline-flex flex-wrap items-center justify-end gap-1">
            <sl-button
              size="small"
              aria-label=${msg(str`Edit node ${node.name}`)}
              ?disabled=${busy}
              @click=${() => this.openEditDialog(node)}
            >
              ${msg("Edit")}
            </sl-button>

            <sl-button
              size="small"
              aria-label=${msg(str`Rotate registration code for ${node.name}`)}
              ?disabled=${busy || revoked}
              @click=${() => this.openRotateDialog(node)}
            >
              <sl-icon slot="prefix" name="arrow-repeat"></sl-icon>
              ${msg("Rotate Code")}
            </sl-button>

            <sl-button
              size="small"
              variant="warning"
              outline
              aria-label=${msg(str`Revoke node ${node.name}`)}
              ?disabled=${busy || revoked}
              @click=${() => this.openRevokeDialog(node)}
            >
              <sl-icon slot="prefix" name="shield-x"></sl-icon>
              ${msg("Revoke")}
            </sl-button>

            ${canDelete
              ? html`
                  <sl-button
                    size="small"
                    variant="danger"
                    outline
                    aria-label=${msg(str`Delete node ${node.name}`)}
                    ?disabled=${busy}
                    @click=${() => this.openDeleteDialog(node)}
                  >
                    ${msg("Delete")}
                  </sl-button>
                `
              : html`
                  <sl-tooltip content=${deleteReason}>
                    <sl-button
                      size="small"
                      variant="danger"
                      outline
                      aria-label=${msg(str`Delete node ${node.name}`)}
                      disabled
                    >
                      ${msg("Delete")}
                    </sl-button>
                  </sl-tooltip>
                `}
          </div>
        </td>
      </tr>
    `;
  }

  private renderNodesSection() {
    const onlineCount = this.nodes.filter((n) => this.nodeIsOnline(n)).length;

    return html`
      <section
        aria-labelledby="sd-nodes-heading"
        class="rounded-lg border border-neutral-200 bg-white shadow-sm"
      >
        <div
          class="flex flex-wrap items-center justify-between gap-3 border-b border-neutral-200 p-4"
        >
          <div>
            <h2
              id="sd-nodes-heading"
              class="text-base font-medium text-neutral-900"
            >
              ${msg("External Crawler Nodes")}
            </h2>
            <p class="text-xs text-neutral-500">
              ${msg(
                str`${this.localize.number(onlineCount)} online / ${this.localize.number(this.nodes.length)} total nodes`,
              )}
            </p>
          </div>
          <sl-button
            size="small"
            ?loading=${this.isLoading}
            @click=${() => void this.fetchNodes()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh")}
          </sl-button>
        </div>

        ${this.loadError
          ? html`
              <div class="p-4">
                <btrix-alert variant="danger">${this.loadError}</btrix-alert>
              </div>
            `
          : nothing}

        <div
          tabindex="0"
          role="region"
          aria-labelledby="sd-nodes-heading"
          class="overflow-x-auto"
        >
          ${this.isLoading && this.nodes.length === 0
            ? html`
                <div class="flex items-center justify-center p-8 text-2xl">
                  <sl-spinner></sl-spinner>
                </div>
              `
            : this.nodes.length === 0
              ? html`
                  <div class="p-8 text-center">
                    <p class="mb-3 text-sm text-neutral-500">
                      ${msg("No external crawler nodes registered yet.")}
                    </p>
                    <sl-button
                      variant="primary"
                      size="small"
                      @click=${this.openCreateDialog}
                    >
                      <sl-icon slot="prefix" name="plus-lg"></sl-icon>
                      ${msg("Create Node")}
                    </sl-button>
                  </div>
                `
              : html`
                  <table class="w-full border-collapse text-left text-sm">
                    <caption class="sr-only">
                      ${msg("Registered external crawler nodes")}
                    </caption>
                    <thead
                      class="border-b border-neutral-200 bg-neutral-50 text-xs uppercase text-neutral-500"
                    >
                      <tr>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Node")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Labels")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Resources")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Slots / Tasks")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Versions")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Status")}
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
                      ${this.nodes.map((n) => this.renderNodeRow(n))}
                    </tbody>
                  </table>
                `}
        </div>
      </section>
    `;
  }

  private renderFormDialog() {
    const isEdit = this.editingNode !== null;
    const title = isEdit ? msg("Edit Crawler Node") : msg("Create Crawler Node");

    return html`
      <btrix-dialog
        class="[--width:34rem]"
        label=${title}
        ?open=${this.formDialogOpen}
        @sl-after-hide=${() => {
          if (this.formDialogOpen) {
            this.closeFormDialog();
          }
        }}
      >
        <form id="sdNodeForm" class="grid gap-4" @submit=${this.onSubmitForm}>
          ${this.formError
            ? html`
                <btrix-alert variant="danger">${this.formError}</btrix-alert>
              `
            : nothing}

          <sl-input
            name="name"
            label=${msg("Node Name")}
            placeholder="worker-eu-1"
            required
            maxlength="100"
            autofocus
            .value=${this.formName}
            @sl-input=${(e: SlInputEvent) => {
              this.formName = (e.target as HTMLInputElement).value;
            }}
          ></sl-input>

          <sl-input
            name="slotsTotal"
            type="number"
            min="1"
            max=${NODE_MAX_SLOTS}
            step="1"
            required
            label=${msg("Total Crawl Slots")}
            help-text=${msg(
              "Maximum concurrent crawls this node can execute.",
            )}
            .value=${this.formSlots}
            @sl-input=${(e: SlInputEvent) => {
              this.formSlots = (e.target as HTMLInputElement).value;
            }}
          ></sl-input>

          <sl-input
            name="labels"
            label=${msg("Labels")}
            placeholder="region=us-east, tier=fast"
            help-text=${msg(
              "Comma-separated key=value pairs used for scheduling (e.g. region=us-east, tier=fast).",
            )}
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            .value=${this.formLabels}
            @sl-input=${(e: SlInputEvent) => {
              this.formLabels = (e.target as HTMLInputElement).value;
            }}
          ></sl-input>

          <sl-switch
            ?checked=${this.formEnabled}
            @sl-change=${(e: Event) => {
              this.formEnabled = (e.target as SlSwitch).checked;
            }}
          >
            ${msg("Enabled for scheduling")}
          </sl-switch>
        </form>

        <div slot="footer" class="flex justify-end gap-2">
          <sl-button
            type="button"
            size="small"
            ?disabled=${this.isSavingForm}
            @click=${this.closeFormDialog}
          >
            ${msg("Cancel")}
          </sl-button>
          <sl-button
            form="sdNodeForm"
            type="submit"
            variant="primary"
            size="small"
            ?loading=${this.isSavingForm}
            ?disabled=${this.isSavingForm}
          >
            ${isEdit ? msg("Save Changes") : msg("Create Node")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  private renderCredentialsDialog() {
    const modal = this.credentialsModal;
    return html`
      <btrix-dialog
        class="[--width:42rem]"
        label=${modal?.title ?? msg("Registration Code")}
        ?open=${modal !== null}
        @sl-after-hide=${() => {
          if (this.credentialsModal) {
            this.credentialsModal = null;
          }
        }}
      >
        ${modal
          ? html`
              <div class="space-y-4 text-sm text-neutral-700">
                <btrix-alert variant="warning">
                  ${msg(
                    "Save this one-time registration code now. It is shown only once and expires after 24 hours or first registration.",
                  )}
                </btrix-alert>

                <div>
                  <div class="mb-1 text-xs font-medium text-neutral-600">
                    ${msg(str`Node: ${modal.nodeName}`)}
                    ${modal.expiresAt
                      ? html` · ${msg("Expires")}:
                        ${this.localize.date(modal.expiresAt)}`
                      : nothing}
                  </div>
                  <btrix-copy-field
                    label=${msg("One-Time Registration Code")}
                    .value=${modal.registrationCode}
                    hoist
                  ></btrix-copy-field>
                </div>

                <div>
                  <div class="mb-1.5 flex items-center justify-between gap-2">
                    <span class="text-xs font-medium text-neutral-700">
                      ${msg("Docker Compose / .env Snippet")}
                    </span>
                    <btrix-copy-button
                      .value=${modal.snippet}
                      content=${msg("Copy snippet")}
                      hoist
                    ></btrix-copy-button>
                  </div>
                  <pre
                    class="overflow-x-auto rounded border border-neutral-200 bg-neutral-50 p-3 font-mono text-xs text-neutral-800"
                  ><code>${modal.snippet}</code></pre>
                </div>
              </div>
            `
          : nothing}

        <div slot="footer" class="flex justify-end">
          <sl-button
            variant="primary"
            size="small"
            autofocus
            @click=${() => {
              this.credentialsModal = null;
            }}
          >
            ${msg("Done")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  private renderRotateDialog() {
    const target = this.rotateTarget;
    return html`
      <btrix-dialog
        label=${msg("Rotate Registration Code")}
        ?open=${target !== null}
        @sl-after-hide=${() => {
          if (this.rotateTarget && !this.isRotating) {
            this.closeRotateDialog();
          }
        }}
      >
        ${target
          ? html`
              <div class="space-y-3 text-sm text-neutral-700">
                ${this.rotateError
                  ? html`<btrix-alert variant="danger"
                      >${this.rotateError}</btrix-alert
                    >`
                  : nothing}
                <p>
                  ${msg(
                    str`Generate a new one-time registration code for "${target.name}"?`,
                  )}
                </p>
                <p class="text-xs text-neutral-500">
                  ${msg(
                    "When the agent registers with the new code, its previous node token will be invalidated immediately.",
                  )}
                </p>
              </div>
            `
          : nothing}

        <div slot="footer" class="flex justify-end gap-2">
          <sl-button
            size="small"
            autofocus
            ?disabled=${this.isRotating}
            @click=${this.closeRotateDialog}
          >
            ${msg("Cancel")}
          </sl-button>
          <sl-button
            size="small"
            variant="primary"
            ?loading=${this.isRotating}
            ?disabled=${this.isRotating}
            @click=${() => void this.onConfirmRotate()}
          >
            ${msg("Rotate Code")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  private renderRevokeDialog() {
    const target = this.revokeTarget;
    return html`
      <btrix-dialog
        label=${msg("Revoke Crawler Node")}
        ?open=${target !== null}
        @sl-after-hide=${() => {
          if (this.revokeTarget && !this.isRevoking) {
            this.closeRevokeDialog();
          }
        }}
      >
        ${target
          ? html`
              <div class="space-y-3 text-sm text-neutral-700">
                ${this.revokeError
                  ? html`<btrix-alert variant="danger"
                      >${this.revokeError}</btrix-alert
                    >`
                  : nothing}
                <p>
                  ${msg(
                    str`Are you sure you want to revoke node "${target.name}" (${target.id})?`,
                  )}
                </p>
                <p class="text-xs text-neutral-500">
                  ${msg(
                    "All API requests from this node will immediately fail with 401, and any running tasks will be handled by offline grace recovery.",
                  )}
                </p>
              </div>
            `
          : nothing}

        <div slot="footer" class="flex justify-end gap-2">
          <sl-button
            size="small"
            autofocus
            ?disabled=${this.isRevoking}
            @click=${this.closeRevokeDialog}
          >
            ${msg("Cancel")}
          </sl-button>
          <sl-button
            size="small"
            variant="warning"
            ?loading=${this.isRevoking}
            ?disabled=${this.isRevoking}
            @click=${() => void this.onConfirmRevoke()}
          >
            ${msg("Revoke Node")}
          </sl-button>
        </div>
      </btrix-dialog>
    `;
  }

  private renderDeleteDialog() {
    const target = this.deleteTarget;
    return html`
      <btrix-dialog
        label=${msg("Delete Crawler Node")}
        ?open=${target !== null}
        @sl-after-hide=${() => {
          if (this.deleteTarget && !this.isDeleting) {
            this.closeDeleteDialog();
          }
        }}
      >
        ${target
          ? html`
              <div class="space-y-3 text-sm text-neutral-700">
                ${this.deleteError
                  ? html`<btrix-alert variant="danger"
                      >${this.deleteError}</btrix-alert
                    >`
                  : nothing}
                <p>
                  ${msg(
                    str`Are you sure you want to permanently delete revoked node "${target.name}" (${target.id})?`,
                  )}
                </p>
              </div>
            `
          : nothing}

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
            ${msg("Delete Node")}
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
        title=${msg("Crawler Nodes – Admin")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="nodes"></btrix-sd-admin-tabs>

      <div class="border-b border-neutral-200 bg-white">
        <header
          class="mx-auto box-border flex w-full max-w-screen-desktop flex-wrap items-center justify-between gap-3 px-3 py-4 md:py-6"
        >
          <h1 class="text-xl font-semibold text-neutral-900">
            ${msg("Crawler Nodes")}
          </h1>
          <sl-button
            variant="primary"
            size="small"
            @click=${this.openCreateDialog}
          >
            <sl-icon slot="prefix" name="plus-lg"></sl-icon>
            ${msg("Create Node")}
          </sl-button>
        </header>
      </div>

      <main
        class="mx-auto box-border w-full max-w-screen-desktop space-y-6 px-3 py-6"
      >
        ${this.renderNodesSection()}
      </main>

      ${this.renderFormDialog()}
      ${this.renderCredentialsDialog()}
      ${this.renderRotateDialog()}
      ${this.renderRevokeDialog()}
      ${this.renderDeleteDialog()}
    `;
  }
}
