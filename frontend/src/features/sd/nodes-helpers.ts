export type NodeLabels = Record<string, string>;

export interface NodeReported {
  cpuCount?: number | null;
  load1?: number | null;
  memTotal?: number | null;
  memAvailable?: number | null;
  diskTotal?: number | null;
  diskFree?: number | null;
  slotsUsed?: number | null;
  agentVersion?: string | null;
  dockerVersion?: string | null;
  crawlerImages?: string[];
}

export interface NodeRegistration {
  expiresAt?: string | null;
  usedAt?: string | null;
}

export interface NodeOut {
  id: string;
  name: string;
  labels: NodeLabels;
  enabled: boolean;
  slotsTotal: number;
  tokenPrefix: string | null;
  registration?: NodeRegistration | null;
  registrationPending?: boolean;
  registrationExpiresAt?: string | null;
  runningTasks?: { taskId: string; crawlId: string; state: string }[];
  revokedAt: string | null;
  lastSeen: string | null;
  lastIp: string | null;
  reported: NodeReported | null;
  online?: boolean;
  activeTasks?: number;
  activeTaskIds?: string[];
  created: string | null;
  createdBy: string | null;
}

export interface NodeCreateIn {
  name: string;
  labels?: NodeLabels;
  slotsTotal: number;
  enabled?: boolean;
}

export interface NodeCreateOut {
  node: NodeOut;
  registrationCode: string;
  expiresAt?: string | null;
  composeSnippet?: string;
  envSnippet?: string;
}

export interface NodeUpdateIn {
  name?: string;
  labels?: NodeLabels;
  slotsTotal?: number;
  enabled?: boolean;
}

export interface NodeRotateOut {
  node?: NodeOut;
  registrationCode: string;
  expiresAt?: string | null;
  composeSnippet?: string;
  envSnippet?: string;
}

export const DEFAULT_OFFLINE_AFTER_SECONDS = 45;
export const NODE_NAME_MAX_LENGTH = 100;
// One Redis database per Agent slot, indexed 0 through 15.
export const NODE_MAX_SLOTS = 16;

const BYTE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"] as const;

export function formatNodeBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return "0 B";
  }
  let unitIndex = 0;
  let value = bytes;
  while (value >= 1024 && unitIndex < BYTE_UNITS.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const formatted =
    unitIndex === 0
      ? String(Math.round(value))
      : Number(value.toFixed(2)).toString();
  return `${formatted} ${BYTE_UNITS[unitIndex]}`;
}

export function isNodeOnline(
  node: Pick<NodeOut, "lastSeen">,
  offlineAfterSeconds: number = DEFAULT_OFFLINE_AFTER_SECONDS,
  nowMs?: number,
): boolean {
  if (!node.lastSeen) {
    return false;
  }
  if (!Number.isFinite(offlineAfterSeconds) || offlineAfterSeconds <= 0) {
    return false;
  }
  const lastSeenMs = Date.parse(node.lastSeen);
  if (!Number.isFinite(lastSeenMs)) {
    return false;
  }
  const currentMs = nowMs ?? Date.now();
  if (!Number.isFinite(currentMs)) {
    return false;
  }
  return currentMs - lastSeenMs <= offlineAfterSeconds * 1000;
}

export function formatNodeLabels(
  labels: Record<string, string> | null | undefined,
): string {
  if (!labels || typeof labels !== "object") {
    return "";
  }
  const parts: string[] = [];
  for (const [rawKey, rawVal] of Object.entries(labels)) {
    const key = rawKey.trim();
    const val = typeof rawVal === "string" ? rawVal.trim() : "";
    if (key && val) {
      parts.push(`${key}=${val}`);
    }
  }
  return parts.join(", ");
}

export function parseLabelsInput(raw: string): Record<string, string> {
  if (typeof raw !== "string") {
    throw new Error("node_invalid_labels");
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return {};
  }
  const labels: Record<string, string> = {};
  for (const segment of trimmed.split(",")) {
    const item = segment.trim();
    if (!item) {
      throw new Error("node_invalid_labels");
    }
    const eqIndex = item.indexOf("=");
    if (eqIndex <= 0) {
      throw new Error("node_invalid_labels");
    }
    const key = item.slice(0, eqIndex).trim();
    const value = item.slice(eqIndex + 1).trim();
    if (!key || !value || /\s/.test(key)) {
      throw new Error("node_invalid_labels");
    }
    labels[key] = value;
  }
  return labels;
}

function validateNodeFields(input: {
  name: string;
  slotsTotal: number;
  labelsRaw?: string;
}): string[] {
  const errors: string[] = [];
  const name = typeof input.name === "string" ? input.name.trim() : "";
  if (!name) {
    errors.push("node_name_required");
  } else if (name.length > NODE_NAME_MAX_LENGTH) {
    errors.push("node_name_too_long");
  }

  if (
    typeof input.slotsTotal !== "number" ||
    !Number.isFinite(input.slotsTotal) ||
    !Number.isInteger(input.slotsTotal) ||
    input.slotsTotal < 1 ||
    input.slotsTotal > NODE_MAX_SLOTS
  ) {
    errors.push("node_invalid_slots");
  }

  if (input.labelsRaw !== undefined) {
    try {
      parseLabelsInput(input.labelsRaw);
    } catch {
      errors.push("node_invalid_labels");
    }
  }

  return errors;
}

export function validateNodeCreate(input: {
  name: string;
  slotsTotal: number;
  labelsRaw?: string;
}): string[] {
  return validateNodeFields(input);
}

export function validateNodeUpdate(input: {
  name: string;
  slotsTotal: number;
  labelsRaw?: string;
}): string[] {
  return validateNodeFields(input);
}

export function formatMemoryUsage(
  memTotal?: number | null,
  memAvailable?: number | null,
): string {
  if (
    memTotal === null ||
    memTotal === undefined ||
    !Number.isFinite(memTotal) ||
    memTotal <= 0
  ) {
    return "—";
  }
  if (
    memAvailable === null ||
    memAvailable === undefined ||
    !Number.isFinite(memAvailable)
  ) {
    return `${formatNodeBytes(memTotal)} total`;
  }
  const used = Math.min(memTotal, Math.max(0, memTotal - memAvailable));
  const pct = Math.round((used / memTotal) * 100);
  return `${formatNodeBytes(used)} / ${formatNodeBytes(memTotal)} (${pct}%)`;
}

export function formatDiskUsage(
  diskTotal?: number | null,
  diskFree?: number | null,
): string {
  const hasFree =
    diskFree !== null &&
    diskFree !== undefined &&
    Number.isFinite(diskFree) &&
    diskFree >= 0;
  const hasTotal =
    diskTotal !== null &&
    diskTotal !== undefined &&
    Number.isFinite(diskTotal) &&
    diskTotal > 0;

  if (hasFree && hasTotal) {
    return `${formatNodeBytes(diskFree)} free / ${formatNodeBytes(diskTotal)}`;
  }
  if (hasFree) {
    return `${formatNodeBytes(diskFree)} free`;
  }
  if (hasTotal) {
    return `${formatNodeBytes(diskTotal)} total`;
  }
  return "—";
}

export function formatCpuLoad(
  load1?: number | null,
  cpuCount?: number | null,
): string {
  const hasCpu =
    cpuCount !== null &&
    cpuCount !== undefined &&
    Number.isFinite(cpuCount) &&
    cpuCount > 0;
  const hasLoad =
    load1 !== null &&
    load1 !== undefined &&
    Number.isFinite(load1) &&
    load1 >= 0;

  if (!hasLoad) {
    return hasCpu ? `— (${Math.round(cpuCount)} CPU)` : "—";
  }

  const loadStr = load1.toFixed(2);
  if (hasCpu) {
    const pct = Math.round((load1 / cpuCount) * 100);
    return `${loadStr} / ${Math.round(cpuCount)} CPU (${pct}%)`;
  }
  return loadStr;
}

export function getNodeActiveTaskIds(
  node: Pick<NodeOut, "activeTaskIds" | "runningTasks">,
): string[] {
  const taskIds = node.runningTasks?.map((task) => task.taskId) ?? node.activeTaskIds;
  if (!Array.isArray(taskIds)) {
    return [];
  }
  return taskIds.filter(
    (id): id is string => typeof id === "string" && id.trim().length > 0,
  );
}

export function getNodeActiveTaskCount(
  node: Pick<NodeOut, "activeTasks" | "activeTaskIds" | "runningTasks">,
): number {
  const ids = getNodeActiveTaskIds(node);
  if (ids.length > 0) {
    return ids.length;
  }
  if (
    typeof node.activeTasks === "number" &&
    Number.isFinite(node.activeTasks) &&
    node.activeTasks >= 0
  ) {
    return Math.floor(node.activeTasks);
  }
  return 0;
}

export function canDeleteNode(
  node: Pick<NodeOut, "revokedAt" | "activeTasks" | "activeTaskIds" | "runningTasks">,
): boolean {
  return Boolean(node.revokedAt) && getNodeActiveTaskCount(node) === 0;
}

export function buildNodeEnvSnippet(options: {
  registrationCode: string;
  mainUrl?: string;
  slotsTotal?: number;
  region?: string;
}): string {
  const mainUrl = options.mainUrl?.trim() || "https://archive.example.com";
  const slots =
    typeof options.slotsTotal === "number" &&
    Number.isFinite(options.slotsTotal) &&
    options.slotsTotal >= 1
      ? Math.floor(options.slotsTotal)
      : 1;
  const lines = [
    `SD_MAIN_URL=${mainUrl}`,
    `SD_REGISTRATION_CODE=${options.registrationCode}`,
    `SD_SLOTS=${slots}`,
  ];
  if (options.region?.trim()) {
    lines.push(`SD_REGION=${options.region.trim()}`);
  }
  return lines.join("\n");
}

export function buildNodeComposeSnippet(options: {
  registrationCode: string;
  mainUrl?: string;
  slotsTotal?: number;
  region?: string;
}): string {
  const envBlock = buildNodeEnvSnippet(options);
  return [
    "# .env (in agent/)",
    envBlock,
    "",
    "# Start the node agent",
    "docker compose up -d",
  ].join("\n");
}
