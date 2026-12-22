import { localized, msg, str } from "@lit/localize";
import type {
  SlInputEvent,
  SlSelectEvent,
  SlSwitch,
} from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import type { BadgeVariant } from "@/components/ui/badge";
import type { PageChangeEvent } from "@/components/ui/pagination";
import needLogin from "@/decorators/needLogin";
import {
  buildTasksQueryParams,
  canCancelTask,
  canRequeueTask,
  formatDurationLabel,
  formatTaskDurationMs,
  formatTaskWaitReason,
  parseGlobalMaxConcurrent,
  parsePriorityInput,
  TASK_PRIORITY_MAX,
  TASK_PRIORITY_MIN,
  type CrawlTaskOut,
  type CrawlTaskPage,
  type SchedulerConfig,
  type SchedulerConfigUpdate,
  type TaskExecutor,
  type TaskState,
} from "@/features/sd/scheduler-types";
import type { APIPaginatedList } from "@/types/api";
import { isApiError } from "@/utils/api";
import type { OrgData } from "@/utils/orgs";

import "@/features/sd/admin-tabs";

const POLL_MS = 5000;
const PAGE_SIZE = 50;

const TASK_STATE_OPTIONS: readonly TaskState[] = [
  "queued",
  "assigned",
  "running",
  "pausing",
  "paused",
  "stopping",
  "finishing",
  "done",
  "failed",
  "canceled",
];

@customElement("btrix-sd-scheduler")
@localized()
@needLogin
export class SdSchedulerPage extends BtrixElement {
  @state()
  private schedulerConfig: SchedulerConfig = {
    dispatchPaused: false,
    globalMaxConcurrent: 0,
  };

  @state()
  private maxConcurrentInput = "0";

  @state()
  private isLoadingScheduler = false;

  @state()
  private hasLoadedScheduler = false;

  @state()
  private isSavingScheduler = false;

  @state()
  private schedulerError: string | null = null;

  @state()
  private tasksPage: CrawlTaskPage | null = null;

  @state()
  private isLoadingTasks = false;

  @state()
  private tasksError: string | null = null;

  @state()
  private orgs: OrgData[] = [];

  @state()
  private filterState = "";

  @state()
  private filterExecutor = "";

  @state()
  private filterNode = "";

  @state()
  private filterOid = "";

  @state()
  private currentPage = 1;

  @state()
  private priorityDrafts: Record<string, string> = {};

  @state()
  private busyTaskIds: Record<string, boolean> = {};

  private pollTimer: number | null = null;
  private nodeFilterTimer: number | null = null;

  connectedCallback() {
    super.connectedCallback();
    document.addEventListener("visibilitychange", this.onVisibilityChange);
    if (this.userInfo?.isSuperAdmin && this.tasksPage) {
      this.schedulePollIfActive();
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener("visibilitychange", this.onVisibilityChange);
    this.clearPollTimer();
    this.clearNodeFilterTimer();
  }

  firstUpdated() {
    if (this.userInfo?.isSuperAdmin) {
      void this.loadInitialData();
    }
  }

  private readonly onVisibilityChange = () => {
    if (document.hidden) {
      this.clearPollTimer();
    } else if (this.userInfo?.isSuperAdmin) {
      const hasActive = this.tasksPage?.items.some((t) => canCancelTask(t));
      if (hasActive) {
        void this.fetchTasks({ silent: true });
      }
    }
  };

  private clearPollTimer() {
    if (this.pollTimer !== null) {
      window.clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private clearNodeFilterTimer() {
    if (this.nodeFilterTimer !== null) {
      window.clearTimeout(this.nodeFilterTimer);
      this.nodeFilterTimer = null;
    }
  }

  private schedulePollIfActive() {
    this.clearPollTimer();
    if (document.hidden) {
      return;
    }
    const hasActive = this.tasksPage?.items.some((t) => canCancelTask(t));
    if (hasActive) {
      this.pollTimer = window.setTimeout(() => {
        void this.fetchTasks({ silent: true });
      }, POLL_MS);
    }
  }

  private async loadInitialData() {
    await Promise.all([
      this.fetchScheduler(),
      this.fetchTasks(),
      this.fetchOrgs(),
    ]);
  }

  private async refreshAll() {
    await Promise.all([this.fetchScheduler(), this.fetchTasks()]);
  }

  private async fetchOrgs() {
    try {
      const data =
        await this.api.fetch<APIPaginatedList<OrgData>>("/orgs?sortBy=name");
      this.orgs = data.items;
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    }
  }

  /** Until the first successful load the form holds defaults, and saving would
   * overwrite the real settings with them. */
  private get isSchedulerLocked() {
    return (
      this.isLoadingScheduler ||
      this.isSavingScheduler ||
      !this.hasLoadedScheduler
    );
  }

  private async fetchScheduler() {
    this.isLoadingScheduler = true;
    this.schedulerError = null;
    try {
      const cfg = await this.api.fetch<SchedulerConfig>("/sd/scheduler");
      this.schedulerConfig = cfg;
      this.maxConcurrentInput = String(cfg.globalMaxConcurrent);
      this.hasLoadedScheduler = true;
    } catch (err) {
      this.schedulerError = this.formatError(err);
    } finally {
      this.isLoadingScheduler = false;
    }
  }

  private async fetchTasks(options?: { silent?: boolean }) {
    if (!options?.silent) {
      this.isLoadingTasks = true;
    }
    this.tasksError = null;
    try {
      const params = buildTasksQueryParams({
        state: this.filterState,
        executor: this.filterExecutor,
        node: this.filterNode,
        oid: this.filterOid,
        page: this.currentPage,
        pageSize: PAGE_SIZE,
      });
      const data = await this.api.fetch<CrawlTaskPage>(
        `/sd/tasks?${params.toString()}`,
      );
      this.tasksPage = data;
      this.prunePriorityDrafts(data.items);
      this.schedulePollIfActive();
    } catch (err) {
      const formatted = this.formatError(err);
      if (!options?.silent) {
        this.tasksError = formatted;
      }
    } finally {
      this.isLoadingTasks = false;
    }
  }

  private prunePriorityDrafts(items: CrawlTaskOut[]) {
    const visibleById = new Map(items.map((item) => [item.id, item]));
    const nextDrafts: Record<string, string> = {};
    for (const [taskId, draft] of Object.entries(this.priorityDrafts)) {
      const item = visibleById.get(taskId);
      if (item && draft !== String(item.priority)) {
        nextDrafts[taskId] = draft;
      }
    }
    this.priorityDrafts = nextDrafts;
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
      case "task_not_found":
        return msg("Task was not found.");
      case "task_bad_state":
        return msg("This action is not allowed in the task's current state.");
      case "task_invalid_priority":
        return msg(
          str`Priority must be an integer between ${TASK_PRIORITY_MIN} and ${TASK_PRIORITY_MAX}.`,
        );
      case "scheduler_invalid_max_concurrent":
        return msg(
          "Global concurrency limit must be a non-negative integer (0 = unlimited).",
        );
      case "not_allowed":
        return msg("Superuser privileges are required.");
      default:
        return code || msg("Request failed.");
    }
  }

  private setTaskBusy(taskId: string, busy: boolean) {
    if (busy) {
      this.busyTaskIds = { ...this.busyTaskIds, [taskId]: true };
    } else {
      const next = { ...this.busyTaskIds };
      delete next[taskId];
      this.busyTaskIds = next;
    }
  }

  private isTaskBusy(taskId: string): boolean {
    return Boolean(this.busyTaskIds[taskId]);
  }

  private replaceTaskInPage(updated: CrawlTaskOut) {
    if (!this.tasksPage || !updated.id) {
      return;
    }
    this.tasksPage = {
      ...this.tasksPage,
      items: this.tasksPage.items.map((t) =>
        t.id === updated.id ? updated : t,
      ),
    };
  }

  private async updateScheduler(
    payload: SchedulerConfigUpdate,
    successMessage: string,
  ): Promise<boolean> {
    this.isSavingScheduler = true;
    this.schedulerError = null;
    try {
      const saved = await this.api.fetch<SchedulerConfig>("/sd/scheduler", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      this.schedulerConfig = saved;
      this.maxConcurrentInput = String(saved.globalMaxConcurrent);
      this.notify.toast({
        message: successMessage,
        variant: "success",
      });
      return true;
    } catch (err) {
      const formatted = this.formatError(err);
      this.schedulerError = formatted;
      this.notify.toast({
        message: formatted,
        variant: "danger",
      });
      return false;
    } finally {
      this.isSavingScheduler = false;
    }
  }

  private async onToggleDispatchPaused(e: Event) {
    const switchEl = e.target as SlSwitch;
    const nextPaused = switchEl.checked;
    const ok = await this.updateScheduler(
      { dispatchPaused: nextPaused },
      nextPaused
        ? msg("Task dispatch paused.")
        : msg("Task dispatch resumed."),
    );
    if (!ok) {
      switchEl.checked = this.schedulerConfig.dispatchPaused;
    } else {
      void this.fetchTasks({ silent: true });
    }
  }

  private async onSaveMaxConcurrent(e: SubmitEvent) {
    e.preventDefault();
    let globalMaxConcurrent: number;
    try {
      globalMaxConcurrent = parseGlobalMaxConcurrent(this.maxConcurrentInput);
    } catch (err) {
      const formatted = this.formatError(err);
      this.schedulerError = formatted;
      this.notify.toast({
        message: formatted,
        variant: "danger",
      });
      return;
    }

    const ok = await this.updateScheduler(
      { globalMaxConcurrent },
      msg("Global concurrency limit updated."),
    );
    if (ok) {
      void this.fetchTasks({ silent: true });
    }
  }

  private async onSavePriority(task: CrawlTaskOut) {
    const raw = this.priorityDrafts[task.id] ?? String(task.priority);
    let priority: number;
    try {
      priority = parsePriorityInput(raw);
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
      return;
    }

    this.setTaskBusy(task.id, true);
    try {
      const updated = await this.api.fetch<CrawlTaskOut>(
        `/sd/tasks/${encodeURIComponent(task.id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ priority }),
        },
      );
      const nextDrafts = { ...this.priorityDrafts };
      delete nextDrafts[task.id];
      this.priorityDrafts = nextDrafts;
      this.replaceTaskInPage(updated);
      this.notify.toast({
        message: msg(str`Updated priority for task ${task.id} to ${priority}.`),
        variant: "success",
      });
      void this.fetchTasks({ silent: true });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setTaskBusy(task.id, false);
    }
  }

  private async onRequeueTask(task: CrawlTaskOut) {
    if (!canRequeueTask(task)) {
      return;
    }
    this.setTaskBusy(task.id, true);
    try {
      const updated = await this.api.fetch<CrawlTaskOut>(
        `/sd/tasks/${encodeURIComponent(task.id)}/requeue`,
        { method: "POST" },
      );
      this.replaceTaskInPage(updated);
      this.notify.toast({
        message: msg(str`Requeued task ${task.id}.`),
        variant: "success",
      });
      await this.fetchTasks({ silent: true });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setTaskBusy(task.id, false);
    }
  }

  private async onCancelTask(task: CrawlTaskOut) {
    if (!canCancelTask(task)) {
      return;
    }
    this.setTaskBusy(task.id, true);
    try {
      const updated = await this.api.fetch<CrawlTaskOut | { success: boolean }>(
        `/sd/tasks/${encodeURIComponent(task.id)}/cancel`,
        { method: "POST" },
      );
      if ("id" in updated) {
        this.replaceTaskInPage(updated);
      }
      this.notify.toast({
        message: msg(str`Canceled task ${task.id}.`),
        variant: "success",
      });
      await this.fetchTasks({ silent: true });
    } catch (err) {
      this.notify.toast({
        message: this.formatError(err),
        variant: "danger",
      });
    } finally {
      this.setTaskBusy(task.id, false);
    }
  }

  private resetFilters() {
    this.clearNodeFilterTimer();
    this.filterState = "";
    this.filterExecutor = "";
    this.filterNode = "";
    this.filterOid = "";
    this.currentPage = 1;
    void this.fetchTasks();
  }

  private stateBadgeVariant(stateValue: TaskState): BadgeVariant {
    switch (stateValue) {
      case "queued":
        return "neutral";
      case "assigned":
        return "sky";
      case "running":
        return "primary";
      case "pausing":
      case "paused":
        return "warning";
      case "stopping":
      case "finishing":
        return "orange";
      case "done":
        return "success";
      case "failed":
        return "danger";
      case "canceled":
      default:
        return "neutral";
    }
  }

  private stateLabel(stateValue: TaskState): string {
    switch (stateValue) {
      case "queued":
        return msg("Queued");
      case "assigned":
        return msg("Assigned");
      case "running":
        return msg("Running");
      case "pausing":
        return msg("Pausing");
      case "paused":
        return msg("Paused");
      case "stopping":
        return msg("Stopping");
      case "finishing":
        return msg("Finishing");
      case "done":
        return msg("Done");
      case "failed":
        return msg("Failed");
      case "canceled":
        return msg("Canceled");
      default:
        return stateValue;
    }
  }

  private waitReasonLabel(reason: string | null): string {
    switch (reason) {
      case "global_limit":
        return msg("Global concurrency limit");
      case "org_limit":
        return msg("Organization concurrency limit");
      case "no_storage_capacity":
        return msg("No storage capacity");
      case "no_executor":
        return msg("No available executor");
      case "requirements_unmet":
        return msg("Requirements unmet");
      case "dispatch_paused":
        return msg("Dispatch paused");
      default:
        return formatTaskWaitReason(reason);
    }
  }

  private executorLabel(executor: TaskExecutor | null): string {
    switch (executor) {
      case "k8s":
        return msg("Kubernetes");
      case "agent":
        return msg("External Node");
      default:
        return msg("Unassigned");
    }
  }

  private orgLabel(task: CrawlTaskOut): string {
    if (task.orgName) {
      return task.orgName;
    }
    return this.orgs.find((o) => o.id === task.oid)?.name || task.oid;
  }

  private workflowLabel(task: CrawlTaskOut): string {
    if (task.workflowName) {
      return task.workflowName;
    }
    return task.cid ?? "—";
  }

  private renderSchedulerControls() {
    return html`
      <section
        aria-labelledby="sd-scheduler-controls-heading"
        class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
      >
        <div
          class="mb-4 flex flex-wrap items-center justify-between gap-2 border-b border-neutral-100 pb-3"
        >
          <div>
            <h2
              id="sd-scheduler-controls-heading"
              class="text-base font-medium text-neutral-900"
            >
              ${msg("Scheduler Controls")}
            </h2>
            <p class="text-xs text-neutral-500">
              ${msg(
                "Pause task dispatch or cap total concurrent crawls across all executors.",
              )}
            </p>
          </div>
          ${!this.hasLoadedScheduler
            ? nothing
            : this.schedulerConfig.dispatchPaused
            ? html`
                <btrix-badge variant="warning" outline>
                  ${msg("Dispatch Paused")}
                </btrix-badge>
              `
            : html`
                <btrix-badge variant="success" outline>
                  ${msg("Dispatch Active")}
                </btrix-badge>
              `}
        </div>

        ${this.schedulerError
          ? html`
              <div class="mb-4">
                <btrix-alert variant="danger"
                  >${this.schedulerError}</btrix-alert
                >
              </div>
            `
          : nothing}

        <div class="flex flex-wrap items-end justify-between gap-6">
          <div class="min-w-56">
            <sl-switch
              ?checked=${this.schedulerConfig.dispatchPaused}
              ?disabled=${this.isSchedulerLocked}
              .helpText=${msg(
                "When paused, new and queued tasks wait until dispatch is resumed.",
              )}
              @sl-change=${(e: Event) => void this.onToggleDispatchPaused(e)}
            >
              ${msg("Pause task dispatch")}
            </sl-switch>
          </div>

          <form
            class="flex flex-wrap items-end gap-3"
            @submit=${this.onSaveMaxConcurrent}
          >
            <sl-input
              label=${msg("Global Max Concurrent Tasks")}
              size="small"
              type="number"
              min="0"
              step="1"
              class="w-52"
              ?disabled=${this.isSchedulerLocked}
              .value=${this.maxConcurrentInput}
              .helpText=${msg("0 = unlimited")}
              @sl-input=${(e: SlInputEvent) => {
                this.maxConcurrentInput = (e.target as HTMLInputElement).value;
              }}
            ></sl-input>

            <sl-button
              type="submit"
              variant="primary"
              size="small"
              class="mb-5"
              ?loading=${this.isSavingScheduler}
              ?disabled=${this.isSchedulerLocked}
            >
              ${msg("Save")}
            </sl-button>
          </form>
        </div>
      </section>
    `;
  }

  private renderFilterBar() {
    const hasFilters = Boolean(
      this.filterState ||
        this.filterExecutor ||
        this.filterNode ||
        this.filterOid,
    );

    return html`
      <div
        class="flex flex-wrap items-end justify-between gap-3 border-b border-neutral-200 p-4"
      >
        <div>
          <h2
            id="sd-task-queue-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Task Queue")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${this.tasksPage
              ? msg(
                  str`${this.localize.number(this.tasksPage.total)} total tasks`,
                )
              : msg("Inspect queued, running, and completed crawl tasks.")}
          </p>
        </div>

        <div class="flex flex-wrap items-end gap-2">
          <sl-select
            label=${msg("State")}
            size="small"
            class="w-40"
            hoist
            clearable
            placeholder=${msg("All states")}
            .value=${this.filterState}
            @sl-change=${(e: SlSelectEvent) => {
              this.filterState = (e.target as HTMLSelectElement).value || "";
              this.currentPage = 1;
              void this.fetchTasks();
            }}
          >
            <sl-option value="">${msg("All states")}</sl-option>
            ${TASK_STATE_OPTIONS.map(
              (st) => html`
                <sl-option value=${st}>${this.stateLabel(st)}</sl-option>
              `,
            )}
          </sl-select>

          <sl-select
            label=${msg("Executor")}
            size="small"
            class="w-40"
            hoist
            clearable
            placeholder=${msg("All executors")}
            .value=${this.filterExecutor}
            @sl-change=${(e: SlSelectEvent) => {
              this.filterExecutor = (e.target as HTMLSelectElement).value || "";
              this.currentPage = 1;
              void this.fetchTasks();
            }}
          >
            <sl-option value="">${msg("All executors")}</sl-option>
            <sl-option value="k8s">${msg("Kubernetes")}</sl-option>
            <sl-option value="agent">${msg("External Node")}</sl-option>
          </sl-select>

          <sl-input
            label=${msg("Node ID")}
            size="small"
            class="w-44"
            clearable
            placeholder=${msg("All nodes")}
            .value=${this.filterNode}
            @sl-input=${(e: SlInputEvent) => {
              this.filterNode = (e.target as HTMLInputElement).value;
              this.clearNodeFilterTimer();
              this.nodeFilterTimer = window.setTimeout(() => {
                this.currentPage = 1;
                void this.fetchTasks();
              }, 300);
            }}
            @sl-clear=${() => {
              this.clearNodeFilterTimer();
              this.filterNode = "";
              this.currentPage = 1;
              void this.fetchTasks();
            }}
          ></sl-input>

          <sl-select
            label=${msg("Organization")}
            size="small"
            class="w-48"
            hoist
            clearable
            placeholder=${msg("All organizations")}
            .value=${this.filterOid}
            @sl-change=${(e: SlSelectEvent) => {
              this.filterOid = (e.target as HTMLSelectElement).value || "";
              this.currentPage = 1;
              void this.fetchTasks();
            }}
          >
            <sl-option value="">${msg("All organizations")}</sl-option>
            ${this.orgs.map(
              (org) =>
                html`<sl-option value=${org.id}>${org.name}</sl-option>`,
            )}
          </sl-select>

          ${hasFilters
            ? html`
                <sl-button size="small" @click=${this.resetFilters}>
                  ${msg("Clear")}
                </sl-button>
              `
            : nothing}

          <sl-button
            size="small"
            ?loading=${this.isLoadingTasks}
            @click=${() => void this.fetchTasks()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh")}
          </sl-button>
        </div>
      </div>
    `;
  }

  private renderTaskRow(task: CrawlTaskOut) {
    const busy = this.isTaskBusy(task.id);
    const priorityDraft =
      this.priorityDrafts[task.id] ?? String(task.priority);
    const priorityDirty = priorityDraft !== String(task.priority);
    const waitReasonText = this.waitReasonLabel(task.waitReason);
    const durationMs = formatTaskDurationMs(task.queuedAt, task.finishedAt);

    return html`
      <tr class="hover:bg-neutral-50">
        <th
          scope="row"
          class="min-w-52 px-4 py-3 text-left align-top font-normal"
        >
          <div class="flex flex-wrap items-center gap-1.5">
            <btrix-badge
              variant=${task.type === "qa" ? "violet" : "primary"}
              outline
            >
              ${task.type === "qa" ? msg("QA") : msg("Crawl")}
            </btrix-badge>
            <span class="font-mono text-xs text-neutral-900" title=${task.id}>
              ${task.id}
            </span>
          </div>
          <div class="mt-1 font-mono text-xs text-neutral-500">
            ${msg("Crawl")}: ${task.crawlId}
          </div>
          ${task.qaSourceCrawlId
            ? html`
                <div class="font-mono text-xs text-neutral-400">
                  ${msg("Source")}: ${task.qaSourceCrawlId}
                </div>
              `
            : nothing}
        </th>

        <td class="whitespace-nowrap px-4 py-3 align-top text-sm text-neutral-800">
          <div>${this.orgLabel(task)}</div>
          ${this.orgLabel(task) !== task.oid
            ? html`
                <div class="font-mono text-xs text-neutral-400">${task.oid}</div>
              `
            : nothing}
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-sm text-neutral-800">
          <div class=${task.workflowName ? "" : "font-mono text-xs text-neutral-700"}>
            ${this.workflowLabel(task)}
          </div>
          ${task.workflowName && task.cid
            ? html`
                <div class="font-mono text-xs text-neutral-400">${task.cid}</div>
              `
            : nothing}
        </td>

        <td class="px-4 py-3 align-top">
          <btrix-badge variant=${this.stateBadgeVariant(task.state)} outline>
            ${this.stateLabel(task.state)}
          </btrix-badge>
          ${waitReasonText
            ? html`
                <div class="mt-1 text-xs text-warning-700">
                  ${waitReasonText}
                </div>
              `
            : nothing}
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-700">
          <div>
            <btrix-badge
              variant=${task.executor === "agent"
                ? "sky"
                : task.executor === "k8s"
                  ? "blue"
                  : "neutral"}
              outline
            >
              ${this.executorLabel(task.executor)}
            </btrix-badge>
          </div>
          ${task.nodeId
            ? html`
                <div class="mt-1 font-mono text-neutral-600">
                  ${msg("Node")}: ${task.nodeId}
                </div>
              `
            : nothing}
          ${task.storageId
            ? html`
                <div class="font-mono text-neutral-400">
                  ${msg("Bucket")}: ${task.storageId}
                </div>
              `
            : nothing}
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top">
          <div class="flex items-center gap-1.5">
            <sl-input
              size="small"
              type="number"
              min=${String(TASK_PRIORITY_MIN)}
              max=${String(TASK_PRIORITY_MAX)}
              step="1"
              class="w-24"
              aria-label=${msg(str`Priority for task ${task.id}`)}
              ?disabled=${busy}
              .value=${priorityDraft}
              @sl-input=${(e: SlInputEvent) => {
                this.priorityDrafts = {
                  ...this.priorityDrafts,
                  [task.id]: (e.target as HTMLInputElement).value,
                };
              }}
              @keydown=${(e: KeyboardEvent) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  void this.onSavePriority(task);
                }
              }}
            ></sl-input>
            <sl-button
              size="small"
              variant=${priorityDirty ? "primary" : "default"}
              aria-label=${msg(str`Save priority for task ${task.id}`)}
              ?disabled=${busy}
              @click=${() => void this.onSavePriority(task)}
            >
              ${msg("Save")}
            </sl-button>
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-700">
          <span class="font-mono">${task.attempt} / ${task.maxAttempts}</span>
        </td>

        <td class="whitespace-nowrap px-4 py-3 align-top text-xs text-neutral-700">
          <div class="font-medium text-neutral-900">
            ${formatDurationLabel(durationMs)}
          </div>
          <div class="text-neutral-500">
            ${this.localize.date(task.queuedAt)}
          </div>
        </td>

        <td class="whitespace-nowrap px-4 py-3 text-right align-top">
          <div class="inline-flex flex-wrap items-center justify-end gap-1">
            ${canRequeueTask(task)
              ? html`
                  <sl-button
                    size="small"
                    variant="primary"
                    outline
                    aria-label=${msg(str`Requeue task ${task.id}`)}
                    ?loading=${busy}
                    ?disabled=${busy}
                    @click=${() => void this.onRequeueTask(task)}
                  >
                    <sl-icon slot="prefix" name="arrow-repeat"></sl-icon>
                    ${msg("Requeue")}
                  </sl-button>
                `
              : nothing}
            ${canCancelTask(task)
              ? html`
                  <sl-button
                    size="small"
                    variant="danger"
                    outline
                    aria-label=${msg(str`Cancel task ${task.id}`)}
                    ?loading=${busy}
                    ?disabled=${busy}
                    @click=${() => void this.onCancelTask(task)}
                  >
                    <sl-icon slot="prefix" name="x-circle"></sl-icon>
                    ${msg("Cancel")}
                  </sl-button>
                `
              : nothing}
            ${!canRequeueTask(task) && !canCancelTask(task)
              ? html`<span class="text-xs text-neutral-400">—</span>`
              : nothing}
          </div>
        </td>
      </tr>
    `;
  }

  private renderQueueSection() {
    const items = this.tasksPage?.items ?? [];

    return html`
      <section
        aria-labelledby="sd-task-queue-heading"
        class="rounded-lg border border-neutral-200 bg-white shadow-sm"
      >
        ${this.renderFilterBar()}

        ${this.tasksError
          ? html`
              <div class="p-4">
                <btrix-alert variant="danger">${this.tasksError}</btrix-alert>
              </div>
            `
          : nothing}

        <div
          tabindex="0"
          role="region"
          aria-labelledby="sd-task-queue-heading"
          class="overflow-x-auto"
        >
          ${this.isLoadingTasks && !this.tasksPage
            ? html`
                <div class="flex items-center justify-center p-8 text-2xl">
                  <sl-spinner></sl-spinner>
                </div>
              `
            : items.length === 0
              ? html`
                  <p class="p-8 text-center text-sm text-neutral-500">
                    ${msg("No tasks match the current filters.")}
                  </p>
                `
              : html`
                  <table class="w-full border-collapse text-left text-sm">
                    <caption class="sr-only">
                      ${msg("Global crawl and QA task queue")}
                    </caption>
                    <thead
                      class="border-b border-neutral-200 bg-neutral-50 text-xs uppercase text-neutral-500"
                    >
                      <tr>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Task / Crawl")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Organization")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Workflow")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("State")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Executor / Node")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Priority")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Attempt")}
                        </th>
                        <th scope="col" class="px-4 py-2.5 font-medium">
                          ${msg("Queued")}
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
                      ${items.map((t) => this.renderTaskRow(t))}
                    </tbody>
                  </table>
                `}
        </div>

        ${this.tasksPage && this.tasksPage.total > this.tasksPage.pageSize
          ? html`
              <div class="flex justify-center border-t border-neutral-200 p-3">
                <btrix-pagination
                  disablePersist
                  page=${this.tasksPage.page}
                  totalCount=${this.tasksPage.total}
                  size=${this.tasksPage.pageSize}
                  @page-change=${(e: PageChangeEvent) => {
                    this.currentPage = e.detail.page;
                    void this.fetchTasks();
                  }}
                ></btrix-pagination>
              </div>
            `
          : nothing}
      </section>
    `;
  }

  render() {
    if (!this.userInfo?.isSuperAdmin) {
      return;
    }

    return html`
      <btrix-document-title
        title=${msg("Task Scheduler – Admin")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="scheduler"></btrix-sd-admin-tabs>

      <div class="border-b border-neutral-200 bg-white">
        <header
          class="mx-auto box-border flex w-full max-w-screen-desktop flex-wrap items-center justify-between gap-3 px-3 py-4 md:py-6"
        >
          <h1 class="text-xl font-semibold text-neutral-900">
            ${msg("Task Scheduler")}
          </h1>
          <sl-button
            size="small"
            ?loading=${this.isLoadingScheduler || this.isLoadingTasks}
            @click=${() => void this.refreshAll()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh All")}
          </sl-button>
        </header>
      </div>

      <main
        class="mx-auto box-border w-full max-w-screen-desktop space-y-6 px-3 py-6"
      >
        ${this.renderSchedulerControls()}
        ${this.renderQueueSection()}
      </main>
    `;
  }
}
