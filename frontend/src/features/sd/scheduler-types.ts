export type TaskState =
  | "queued"
  | "assigned"
  | "running"
  | "pausing"
  | "paused"
  | "stopping"
  | "finishing"
  | "done"
  | "failed"
  | "canceled";

export type TaskExecutor = "k8s" | "agent";

export type TaskWaitReason =
  | "global_limit"
  | "org_limit"
  | "no_storage_capacity"
  | "no_executor"
  | "requirements_unmet"
  | "dispatch_paused";

export type TaskType = "crawl" | "qa";

export interface TaskRequirements {
  browserWindows: number;
  needsProfile: boolean;
  dedupe: boolean;
  qa: boolean;
  proxy: boolean;
  regions: string[];
  nodeId?: string | null;
}

export interface TaskLease {
  id: string;
  nodeId: string;
  expiresAt: string;
  ackDeadline: string;
}

export interface TaskDesired {
  pause: boolean;
  stop: boolean;
  cancel: boolean;
}

export interface TaskHistoryEntry {
  at: string;
  state: TaskState;
  reason?: string | null;
}

export interface CrawlTaskOut {
  id: string;
  crawlId: string;
  qaSourceCrawlId?: string | null;
  oid: string;
  cid: string | null;
  type: TaskType;
  priority: number;
  state: TaskState;
  waitReason: TaskWaitReason | null;
  requirements?: TaskRequirements;
  executor: TaskExecutor | null;
  nodeId: string | null;
  storageId: string | null;
  lease?: TaskLease | null;
  attempt: number;
  maxAttempts: number;
  lastSeq?: number;
  desired?: TaskDesired;
  queuedAt: string;
  assignedAt: string | null;
  startedAt: string | null;
  finishedAt: string | null;
  lastProgressAt?: string | null;
  nextAttemptAt?: string | null;
  history?: TaskHistoryEntry[];
  orgName?: string | null;
  workflowName?: string | null;
}

export interface CrawlTaskPage {
  items: CrawlTaskOut[];
  total: number;
  page: number;
  pageSize: number;
}

export interface SchedulerConfig {
  dispatchPaused: boolean;
  globalMaxConcurrent: number;
}

export interface SchedulerConfigUpdate {
  dispatchPaused?: boolean;
  globalMaxConcurrent?: number;
}

export interface TasksFilterInput {
  state?: string;
  executor?: string;
  node?: string;
  oid?: string;
  page?: number;
  pageSize?: number;
}

export const TASK_PRIORITY_MIN = -1000;
export const TASK_PRIORITY_MAX = 1000;

const ACTIVE_CANCELABLE_STATES: ReadonlySet<TaskState> = new Set<TaskState>([
  "queued",
  "assigned",
  "running",
  "pausing",
  "paused",
  "stopping",
  "finishing",
]);

function parseStrictInteger(raw: string | number, errorCode: string): number {
  let num: number;
  if (typeof raw === "number") {
    num = raw;
  } else if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!/^[+-]?\d+$/.test(trimmed)) {
      throw new Error(errorCode);
    }
    num = Number(trimmed);
  } else {
    throw new Error(errorCode);
  }

  if (!Number.isSafeInteger(num)) {
    throw new Error(errorCode);
  }
  return num === 0 ? 0 : num;
}

export function parsePriorityInput(raw: string | number): number {
  const value = parseStrictInteger(raw, "task_invalid_priority");
  if (value < TASK_PRIORITY_MIN || value > TASK_PRIORITY_MAX) {
    throw new Error("task_invalid_priority");
  }
  return value;
}

export function parseGlobalMaxConcurrent(raw: string | number): number {
  const value = parseStrictInteger(raw, "scheduler_invalid_max_concurrent");
  if (value < 0) {
    throw new Error("scheduler_invalid_max_concurrent");
  }
  return value;
}

export function canRequeueTask(task: Pick<CrawlTaskOut, "state">): boolean {
  return task.state === "failed";
}

export function canCancelTask(task: Pick<CrawlTaskOut, "state">): boolean {
  return ACTIVE_CANCELABLE_STATES.has(task.state);
}

const WAIT_REASON_LABELS: Record<TaskWaitReason, string> = {
  global_limit: "Global concurrency limit",
  org_limit: "Organization concurrency limit",
  no_storage_capacity: "No storage capacity",
  no_executor: "No available executor",
  requirements_unmet: "Requirements unmet",
  dispatch_paused: "Dispatch paused",
};

export function formatTaskWaitReason(reason: string | null): string {
  if (!reason) {
    return "";
  }
  const trimmed = reason.trim();
  if (!trimmed) {
    return "";
  }
  if (trimmed in WAIT_REASON_LABELS) {
    return WAIT_REASON_LABELS[trimmed as TaskWaitReason];
  }
  return trimmed;
}

export function formatTaskDurationMs(
  queuedAt: string,
  finishedAt: string | null,
  nowMs?: number,
): number {
  const startMs = Date.parse(queuedAt);
  if (!Number.isFinite(startMs)) {
    return 0;
  }
  const endMs = finishedAt !== null ? Date.parse(finishedAt) : (nowMs ?? Date.now());
  if (!Number.isFinite(endMs)) {
    return 0;
  }
  return Math.max(0, endMs - startMs);
}

export function formatDurationLabel(durationMs: number): string {
  if (!Number.isFinite(durationMs) || durationMs <= 0) {
    return "0s";
  }
  const totalSeconds = Math.floor(durationMs / 1000);
  if (totalSeconds < 60) {
    return `${totalSeconds}s`;
  }
  const totalMinutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (totalMinutes < 60) {
    return seconds > 0 ? `${totalMinutes}m ${seconds}s` : `${totalMinutes}m`;
  }
  const totalHours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (totalHours < 24) {
    return minutes > 0 ? `${totalHours}h ${minutes}m` : `${totalHours}h`;
  }
  const days = Math.floor(totalHours / 24);
  const hours = totalHours % 24;
  return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
}

export function buildTasksQueryParams(
  filters: TasksFilterInput,
): URLSearchParams {
  const params = new URLSearchParams();

  const page =
    typeof filters.page === "number" &&
    Number.isFinite(filters.page) &&
    Number.isInteger(filters.page) &&
    filters.page >= 1
      ? filters.page
      : 1;
  const pageSize =
    typeof filters.pageSize === "number" &&
    Number.isFinite(filters.pageSize) &&
    Number.isInteger(filters.pageSize) &&
    filters.pageSize >= 1
      ? filters.pageSize
      : 50;

  params.set("page", String(page));
  params.set("pageSize", String(pageSize));

  const state = filters.state?.trim();
  if (state) {
    params.set("state", state);
  }
  const executor = filters.executor?.trim();
  if (executor) {
    params.set("executor", executor);
  }
  const node = filters.node?.trim();
  if (node) {
    params.set("node", node);
  }
  const oid = filters.oid?.trim();
  if (oid) {
    params.set("oid", oid);
  }

  return params;
}
