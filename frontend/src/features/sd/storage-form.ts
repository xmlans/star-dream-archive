export type StorageProvider = "r2" | "s3" | "b2" | "minio" | "other";
export type StorageRole = "pool" | "replica";
export type StorageStatus = "active" | "readonly" | "disabled";
export type StorageHealth = "ok" | "degraded" | "failed" | "unknown";
export type AccessAddressingStyle = "virtual" | "path";

export interface HealthLogEntry {
  at: string;
  ok: boolean;
  ms: number;
  error: string | null;
}

export interface ProbeStep {
  step: "address" | "write" | "read" | "delete" | "list";
  ok: boolean;
  ms: number;
  error: string | null;
}

export interface ProbeResult {
  ok: boolean;
  steps: ProbeStep[];
  error: string | null;
}

export interface StorageEditValues {
  name: string;
  provider: StorageProvider;
  endpointUrl: string;
  bucket: string;
  prefix: string;
  region: string;
  accessEndpointUrl: string | null;
  accessAddressingStyle: AccessAddressingStyle;
  role: StorageRole;
  status: StorageStatus;
  quotaBytes: number;
  priority: number;
  weight: number;
}

export interface StorageEditForm extends StorageEditValues {
  accessKey: string;
  secretKey: string;
}

export interface StorageBackendOut extends StorageEditValues {
  id: string;
  accessKeyMasked: string;
  secretKeyMasked: string;
  health: StorageHealth;
  usedBytes: number;
  objectCount: number;
  replicaBytes: number;
  healthLog: HealthLogEntry[];
  created: string | null;
  modified: string | null;
  locked: boolean;
}

export interface StorageBackendIn extends StorageEditValues {
  accessKey: string;
  secretKey: string;
}

export interface StorageTestIn {
  storageId: string | null;
  endpointUrl: string;
  bucket: string;
  prefix: string;
  region: string;
  accessEndpointUrl: string | null;
  accessKey: string;
  secretKey: string;
}

export type StorageUpdate = Partial<StorageEditForm>;

export type StorageOpType = "migrate" | "verify";
export type StorageOpState =
  | "queued"
  | "running"
  | "paused"
  | "canceled"
  | "complete"
  | "failed";
export type FileCheckKind = "quick" | "deep";

export interface StorageOpCounts {
  total: number;
  done: number;
  failed: number;
  skipped: number;
  bytes: number;
}

export interface StorageOpError {
  filename: string;
  error: string;
  at: string;
}

export interface StorageOpOut {
  id: string;
  type: StorageOpType;
  source: string;
  target: string | null;
  orgId: string | null;
  kind: FileCheckKind | null;
  deleteSourceAfterDays: number | null;
  state: StorageOpState;
  counts: StorageOpCounts;
  errors: StorageOpError[];
  blockedReason: string | null;
  trigger: "manual" | "schedule";
  created: string;
  createdBy: string | null;
  started: string | null;
  finished: string | null;
  modified: string;
}

export interface StorageOpPage {
  items: StorageOpOut[];
  total: number;
  page: number;
  pageSize: number;
}

export interface StorageOpCreateInput {
  type: StorageOpType;
  source: string;
  target?: string | null;
  orgId?: string | null;
  kind?: FileCheckKind | null;
  deleteSourceAfterDays?: number | null;
}

export interface StorageOpIn {
  type: StorageOpType;
  source: string;
  target: string | null;
  orgId: string | null;
  kind: FileCheckKind | null;
  deleteSourceAfterDays: number | null;
}

export interface FileCheckOut {
  filename: string;
  storageId: string;
  kind: FileCheckKind;
  ok: boolean;
  error: string | null;
  checkedAt: string;
  size: number | null;
  oid: string | null;
}

export interface FileCheckPage {
  items: FileCheckOut[];
  total: number;
  page: number;
  pageSize: number;
}

export type OrgStoragePolicyMode = "pool" | "pinned";

export interface OrgStoragePolicy {
  mode: OrgStoragePolicyMode;
  storageId: string | null;
}

export function normalizeAccessEndpointUrl(
  value: string | null | undefined,
): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function assertIntegerRange(
  value: number,
  code: string,
  min: number,
  max?: number,
): number {
  if (
    typeof value !== "number" ||
    !Number.isFinite(value) ||
    !Number.isSafeInteger(value) ||
    value < min ||
    (max !== undefined && value > max)
  ) {
    throw new Error(code);
  }
  return value;
}

function normalizeValues(values: StorageEditValues): StorageEditValues {
  return {
    name: values.name.trim(),
    provider: values.provider,
    endpointUrl: values.endpointUrl.trim(),
    bucket: values.bucket.trim(),
    prefix: values.prefix.trim(),
    region: values.region.trim(),
    accessEndpointUrl: normalizeAccessEndpointUrl(values.accessEndpointUrl),
    accessAddressingStyle: values.accessAddressingStyle,
    role: values.role,
    status: values.status,
    quotaBytes: values.quotaBytes,
    priority: values.priority,
    weight: values.weight,
  };
}

function validateNumericFields(values: StorageEditValues): void {
  assertIntegerRange(values.quotaBytes, "storage_invalid_quota", 0);
  assertIntegerRange(values.priority, "storage_invalid_priority", -100, 100);
  assertIntegerRange(values.weight, "storage_invalid_weight", 1, 100);
}

// Never prefill credentials from the masked API response.
export function makeStorageEditForm(
  values: StorageEditValues,
): StorageEditForm {
  return {
    name: values.name,
    provider: values.provider,
    endpointUrl: values.endpointUrl,
    bucket: values.bucket,
    prefix: values.prefix,
    region: values.region,
    accessEndpointUrl: normalizeAccessEndpointUrl(values.accessEndpointUrl),
    accessAddressingStyle: values.accessAddressingStyle,
    role: values.role,
    status: values.status,
    quotaBytes: values.quotaBytes,
    priority: values.priority,
    weight: values.weight,
    accessKey: "",
    secretKey: "",
  };
}

export function storageValidationErrors(
  form: StorageEditForm,
  options?: { isCreate?: boolean },
): string[] {
  const errors: string[] = [];
  const normalized = normalizeValues(form);
  if (!normalized.name) {
    errors.push("storage_name_required");
  }
  if (!normalized.endpointUrl) {
    errors.push("storage_endpoint_required");
  }
  if (!normalized.bucket) {
    errors.push("storage_bucket_required");
  }
  const accessKey = form.accessKey.trim();
  const secretKey = form.secretKey.trim();
  if (options?.isCreate) {
    if (!accessKey || !secretKey) {
      errors.push("storage_keys_required");
    }
  } else {
    if (
      (form.accessKey.length > 0 && !accessKey) ||
      (form.secretKey.length > 0 && !secretKey)
    ) {
      errors.push("storage_whitespace_credentials");
    }
  }
  if (
    typeof form.quotaBytes !== "number" ||
    !Number.isFinite(form.quotaBytes) ||
    !Number.isSafeInteger(form.quotaBytes) ||
    form.quotaBytes < 0
  ) {
    errors.push("storage_invalid_quota");
  }
  if (
    typeof form.priority !== "number" ||
    !Number.isFinite(form.priority) ||
    !Number.isInteger(form.priority) ||
    form.priority < -100 ||
    form.priority > 100
  ) {
    errors.push("storage_invalid_priority");
  }
  if (
    typeof form.weight !== "number" ||
    !Number.isFinite(form.weight) ||
    !Number.isInteger(form.weight) ||
    form.weight < 1 ||
    form.weight > 100
  ) {
    errors.push("storage_invalid_weight");
  }
  return errors;
}

const editableFields = [
  "name",
  "provider",
  "endpointUrl",
  "bucket",
  "prefix",
  "region",
  "accessEndpointUrl",
  "accessAddressingStyle",
  "role",
  "status",
  "quotaBytes",
  "priority",
  "weight",
] as const;

export function buildStorageUpdate(
  original: StorageEditValues,
  form: StorageEditForm,
  locked: boolean,
): StorageUpdate {
  const normOrig = normalizeValues(original);
  const normForm = normalizeValues(form);
  if (!normForm.name) {
    throw new Error("storage_name_required");
  }
  if (!normForm.endpointUrl) {
    throw new Error("storage_endpoint_required");
  }
  if (!normForm.bucket) {
    throw new Error("storage_bucket_required");
  }
  validateNumericFields(normForm);

  const update: StorageUpdate = {};
  for (const key of editableFields) {
    if (normForm[key] === normOrig[key]) {
      continue;
    }
    if (
      locked &&
      (key === "endpointUrl" || key === "bucket" || key === "prefix")
    ) {
      throw new Error("storage_locked_field");
    }
    Object.assign(update, { [key]: normForm[key] });
  }

  const accessKey = form.accessKey.trim();
  const secretKey = form.secretKey.trim();
  if (form.accessKey.length > 0 && !accessKey) {
    throw new Error("storage_whitespace_credentials");
  }
  if (form.secretKey.length > 0 && !secretKey) {
    throw new Error("storage_whitespace_credentials");
  }
  if (accessKey) {
    update.accessKey = accessKey;
  }
  if (secretKey) {
    update.secretKey = secretKey;
  }
  return update;
}

export function buildStorageCreate(form: StorageEditForm): StorageBackendIn {
  const norm = normalizeValues(form);
  if (!norm.name) {
    throw new Error("storage_name_required");
  }
  if (!norm.endpointUrl) {
    throw new Error("storage_endpoint_required");
  }
  if (!norm.bucket) {
    throw new Error("storage_bucket_required");
  }
  validateNumericFields(norm);

  const accessKey = form.accessKey.trim();
  const secretKey = form.secretKey.trim();
  if (!accessKey || !secretKey) {
    throw new Error("storage_keys_required");
  }

  return {
    ...norm,
    accessKey,
    secretKey,
  };
}

export function buildStorageTest(
  form: StorageEditForm,
  storageId?: string,
): StorageTestIn {
  const norm = normalizeValues(form);
  if (!norm.endpointUrl) {
    throw new Error("storage_endpoint_required");
  }
  if (!norm.bucket) {
    throw new Error("storage_bucket_required");
  }
  const normalizedStorageId = storageId?.trim() || null;
  const accessKey = form.accessKey.trim();
  const secretKey = form.secretKey.trim();
  if (form.accessKey.length > 0 && !accessKey) {
    throw new Error("storage_whitespace_credentials");
  }
  if (form.secretKey.length > 0 && !secretKey) {
    throw new Error("storage_whitespace_credentials");
  }
  if (!normalizedStorageId && (!accessKey || !secretKey)) {
    throw new Error("storage_keys_required");
  }

  return {
    storageId: normalizedStorageId,
    endpointUrl: norm.endpointUrl,
    bucket: norm.bucket,
    prefix: norm.prefix,
    region: norm.region,
    accessEndpointUrl: norm.accessEndpointUrl,
    accessKey,
    secretKey,
  };
}

export function buildStorageOpCreate(input: StorageOpCreateInput): StorageOpIn {
  const source = input.source.trim();
  if (!source) {
    throw new Error("storage_source_required");
  }
  const target = input.target ? input.target.trim() || null : null;
  const orgId = input.orgId ? input.orgId.trim() || null : null;

  if (input.type === "migrate") {
    if (!target) {
      throw new Error("storage_op_target_required");
    }
    if (target === source) {
      throw new Error("storage_op_same_storage");
    }
    let deleteSourceAfterDays: number | null = null;
    if (
      input.deleteSourceAfterDays !== undefined &&
      input.deleteSourceAfterDays !== null
    ) {
      deleteSourceAfterDays = assertIntegerRange(
        input.deleteSourceAfterDays,
        "storage_op_invalid_delete_days",
        0,
        365,
      );
    }
    return {
      type: "migrate",
      source,
      target,
      orgId,
      kind: null,
      deleteSourceAfterDays,
    };
  }

  const opType: string = input.type;
  if (opType === "verify") {
    if (target) {
      throw new Error("storage_op_target_not_allowed");
    }
    if (input.kind !== "quick" && input.kind !== "deep") {
      throw new Error("storage_op_kind_required");
    }
    return {
      type: "verify",
      source,
      target: null,
      orgId,
      kind: input.kind,
      deleteSourceAfterDays: null,
    };
  }

  throw new Error("storage_op_invalid_type");
}

export function buildOrgStoragePolicy(
  mode: OrgStoragePolicyMode,
  storageId?: string | null,
): OrgStoragePolicy {
  const modeValue: string = mode;
  if (modeValue === "pool") {
    return { mode: "pool", storageId: null };
  }
  if (modeValue === "pinned") {
    const trimmed = storageId?.trim() || "";
    if (!trimmed) {
      throw new Error("storage_id_required");
    }
    return { mode: "pinned", storageId: trimmed };
  }
  throw new Error("storage_policy_invalid_mode");
}

const BYTE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"] as const;

export function formatStorageBytes(bytes: number): string {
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

export const formatBytes = formatStorageBytes;

export function computeUsagePercent(
  usedBytes: number,
  quotaBytes: number,
): number {
  if (
    !Number.isFinite(quotaBytes) ||
    quotaBytes <= 0 ||
    !Number.isFinite(usedBytes) ||
    usedBytes <= 0
  ) {
    return 0;
  }
  return Math.min(100, Math.round((usedBytes / quotaBytes) * 1000) / 10);
}

export interface StorageCapacity {
  /** Bytes in the buckets that have a quota, copies included */
  usedBytes: number;
  quotaBytes: number;
  percent: number;
  /** Quota left in enabled buckets */
  freeBytes: number;
  /** Buckets without a quota can't be part of a total */
  unlimitedCount: number;
  unlimitedUsedBytes: number;
}

/** Add up buckets of one role. */
export function summarizeCapacity(
  buckets: Pick<
    StorageBackendOut,
    "status" | "quotaBytes" | "usedBytes" | "replicaBytes"
  >[],
): StorageCapacity {
  const total: StorageCapacity = {
    usedBytes: 0,
    quotaBytes: 0,
    percent: 0,
    freeBytes: 0,
    unlimitedCount: 0,
    unlimitedUsedBytes: 0,
  };
  for (const { status, quotaBytes, ...bucket } of buckets) {
    const used = bucket.usedBytes + bucket.replicaBytes;
    if (quotaBytes <= 0) {
      total.unlimitedCount += 1;
      total.unlimitedUsedBytes += used;
      continue;
    }
    total.usedBytes += used;
    total.quotaBytes += quotaBytes;
    if (status === "active") {
      total.freeBytes += Math.max(0, quotaBytes - used);
    }
  }
  total.percent = computeUsagePercent(total.usedBytes, total.quotaBytes);
  return total;
}
