export interface PortalExternalLink {
  id?: string;
  label: string;
  url: string;
  code?: string | null;
  note?: string | null;
}

export interface PortalCollectionSummary {
  id: string;
  slug: string;
  oid: string;
  orgSlug?: string | null;
  orgName?: string | null;
  name: string;
  caption?: string | null;
  description?: string | null;
  pageCount: number;
  uniquePageCount?: number;
  totalSize?: number;
  crawlCount?: number;
  dateEarliest?: string | null;
  dateLatest?: string | null;
  modified?: string | null;
  created?: string | null;
  hasThumbnail?: boolean;
  defaultThumbnailName?: string | null;
}

interface PublicItemTotals {
  items: number;
  pages: number;
  bytes: number;
}

export interface PortalResponse {
  stats?: {
    collections: number;
    downloadable: number;
    pages: number | null;
    bytes: number | null;
    byType: Record<"crawl" | "upload", PublicItemTotals> | null;
  };
  siteName?: string;
  intro?: string;
  portalIntro?: string;
  featuredCollections: PortalCollectionSummary[];
  recentCollections: PortalCollectionSummary[];
}

export type MediaKind = "ebook" | "audiobook";

export interface LibraryParams {
  kind: MediaKind;
  q?: string;
  page?: number;
}

export interface MediaItem {
  id: string;
  title: string;
  authors: string[];
  description: string;
  format: "pdf" | "epub" | "mp3" | "m4b";
  size: number;
  orgName: string;
  allowDownload: boolean;
}

/** One public title, without the organization's name */
export type MediaDetails = Omit<MediaItem, "orgName"> & { kind: MediaKind };

export interface PublicMediaResponse {
  kind: MediaKind;
  items: MediaItem[];
  total: number;
  page: number;
  pageSize: number;
  serviceUrl: string | null;
}

export interface LibrarySearchGroup<T> {
  items: T[];
  total: number;
}

export interface LibrarySearchResponse {
  q: string;
  limit: number;
  web: LibrarySearchGroup<PublicSearchItem>;
  ebook: LibrarySearchGroup<MediaItem>;
  audiobook: LibrarySearchGroup<MediaItem>;
  total: number;
}

export function parseLibraryParams(search: string): Required<LibraryParams> {
  const qs = new URLSearchParams(search);
  return {
    kind: qs.get("kind") === "audiobook" ? "audiobook" : "ebook",
    q: qs.get("q")?.trim() ?? "",
    page: parsePositiveInt(qs.get("page")) ?? 1,
  };
}

function libraryQuery(params: LibraryParams, includeFirstPage = false) {
  const qs = new URLSearchParams({ kind: params.kind });
  if (params.q?.trim()) qs.set("q", params.q.trim());
  const page = parsePositiveInt(params.page) ?? 1;
  if (includeFirstPage || page > 1) qs.set("page", String(page));
  return qs.toString();
}

export function buildLibraryHref(params: LibraryParams): string {
  return `/library?${libraryQuery(params)}`;
}

export function buildMediaApiUrl(params: LibraryParams): string {
  return `/api/sd/public/media?${libraryQuery(params, true)}`;
}

export function buildLibrarySearchHref(q: string): string {
  const qs = new URLSearchParams({ scope: "all" });
  const trimmed = q.trim();
  if (trimmed) {
    qs.set("q", trimmed);
  }
  return `/search?${qs.toString()}`;
}

export function buildLibrarySearchApiUrl(q: string, limit?: number): string {
  const qs = new URLSearchParams();
  qs.set("q", q.trim());
  const parsedLimit = parsePositiveInt(limit);
  if (parsedLimit) {
    qs.set("limit", String(parsedLimit));
  }
  return `/api/sd/public/library-search?${qs.toString()}`;
}

export function mediaServiceHref(value: string | null): string | null {
  if (!value || /[\\\s]/.test(value)) return null;
  if (value.startsWith("/") && !value.startsWith("//")) return value;
  if (!/^https:\/\//i.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.username || url.password) {
      return null;
    }
    return url.href;
  } catch {
    return null;
  }
}

export function formatArchiveBytes(bytes: number, locale?: string): string {
  const units = ["B", "KB", "MB", "GB", "TB", "PB", "EB"];
  let index = 0;
  while (bytes >= 1000 && index < units.length - 1) {
    bytes /= 1000;
    index++;
  }
  return `${bytes.toLocaleString(locale, { maximumFractionDigits: 2 })} ${units[index]}`;
}

export interface PublicCaptureCollectionRef {
  id: string;
  slug?: string | null;
  name?: string | null;
  oid?: string | null;
  orgSlug?: string | null;
  orgName?: string | null;
}

export interface PublicCaptureItem {
  id?: string;
  url: string;
  urlKey?: string;
  host?: string;
  ts: string;
  title?: string | null;
  status?: number | null;
  mime?: string | null;
  crawlId?: string;
  oid?: string;
  orgSlug?: string | null;
  orgName?: string | null;
  collIds?: string[];
  collections?: PublicCaptureCollectionRef[];
  externalLinks?: PortalExternalLink[];
}

export interface PublicCaptureYearSummary {
  year: number;
  count: number;
}

export interface PublicCapturesResponse {
  page: number;
  pageSize: number;
  url?: string;
  urlKey?: string;
  prefix?: boolean;
  year?: number | null;
  total?: number;
  years: PublicCaptureYearSummary[];
  items: PublicCaptureItem[];
  externalLinks?: PortalExternalLink[];
}

export interface PublicSearchItem {
  id?: string;
  url: string;
  urlKey?: string;
  host?: string;
  ts: string;
  title?: string | null;
  status?: number | null;
  mime?: string | null;
  crawlId?: string;
  oid?: string;
  orgSlug?: string | null;
  orgName?: string | null;
  collIds?: string[];
  collections?: PublicCaptureCollectionRef[];
  externalLinks?: PortalExternalLink[];
}

export interface PublicSearchResponse {
  q?: string;
  page: number;
  pageSize: number;
  total: number;
  items: PublicSearchItem[];
}

export interface PublicCollectionsOrgOption {
  oid?: string;
  id?: string;
  slug?: string;
  name: string;
  count?: number;
}

export type PublicCollectionsSort = "modified" | "name";

export interface PublicCollectionsResponse {
  items: PortalCollectionSummary[];
  total: number;
  page: number;
  pageSize: number;
  orgs?: PublicCollectionsOrgOption[];
}

export interface SearchClassification {
  kind: "url" | "keyword";
  query: string;
}

export interface MonthCaptureGroup<T extends { ts: string }> {
  month: number;
  count: number;
  items: T[];
}

export interface YearCaptureGroup<T extends { ts: string }> {
  year: number;
  count: number;
  months: MonthCaptureGroup<T>[];
}

export interface PortalPageHrefParams {
  path?: "/" | "/search" | "/collections" | "portal" | "search" | "collections";
  url?: string | null;
  prefix?: boolean | 0 | 1 | "0" | "1" | null;
  year?: number | string | null;
  q?: string | null;
  org?: string | null;
  sort?: string | null;
  page?: number | null;
}

export interface ParsedSearchPageParams {
  mode: "all" | "url" | "keyword" | "idle";
  url: string;
  prefix: boolean;
  year: number | null;
  q: string;
  page: number;
}

export interface ParsedCollectionsPageParams {
  q: string;
  org: string;
  sort: PublicCollectionsSort;
  page: number;
}

const COMMON_FILE_EXTENSIONS = new Set([
  "css",
  "csv",
  "gif",
  "gz",
  "htm",
  "html",
  "jpeg",
  "jpg",
  "js",
  "json",
  "md",
  "pdf",
  "png",
  "py",
  "svg",
  "tar",
  "ts",
  "txt",
  "wacz",
  "webp",
  "xml",
  "yaml",
  "yml",
  "zip",
]);

function isLikelyHostname(hostname: string): boolean {
  if (!hostname || hostname.endsWith(".")) {
    return false;
  }
  const labels = hostname.split(".");
  if (labels.length < 2) {
    return false;
  }
  for (const label of labels) {
    if (
      !label ||
      !/^[a-z0-9-]+$/i.test(label) ||
      label.startsWith("-") ||
      label.endsWith("-")
    ) {
      return false;
    }
  }
  const tld = labels[labels.length - 1];
  return /^(?:[a-z]{2,}|xn--[a-z0-9]{2,})$/i.test(tld);
}

export function classifySearchQuery(input: string): SearchClassification {
  if (typeof input !== "string") {
    return { kind: "keyword", query: "" };
  }
  const trimmed = input.trim();
  if (!trimmed) {
    return { kind: "keyword", query: "" };
  }

  if (/\s/.test(trimmed)) {
    return { kind: "keyword", query: trimmed };
  }

  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      if (
        (parsed.protocol === "http:" || parsed.protocol === "https:") &&
        parsed.hostname.length > 0
      ) {
        return { kind: "url", query: trimmed };
      }
    } catch {
      return { kind: "keyword", query: trimmed };
    }
    return { kind: "keyword", query: trimmed };
  }

  // Reject other explicit URI schemes (e.g. mailto:, javascript:, data:)
  if (
    /^[a-z][a-z0-9+.-]*:/i.test(trimmed) &&
    !/^[a-z0-9.-]+:\d+(?:[/?#]|$)/i.test(trimmed)
  ) {
    return { kind: "keyword", query: trimmed };
  }

  // Domain-like bare input (e.g. example.com, example.com/path?x=1, sub.site.org:8080/p)
  if (!trimmed.includes(".")) {
    return { kind: "keyword", query: trimmed };
  }

  try {
    const parsed = new URL(`https://${trimmed}`);
    if (!isLikelyHostname(parsed.hostname)) {
      return { kind: "keyword", query: trimmed };
    }

    const hasPathOrPortOrQuery =
      trimmed.includes("/") ||
      trimmed.includes("?") ||
      trimmed.includes("#") ||
      Boolean(parsed.port);

    if (!hasPathOrPortOrQuery) {
      const labels = parsed.hostname.toLowerCase().split(".");
      const tld = labels[labels.length - 1];
      if (labels.length === 2 && COMMON_FILE_EXTENSIONS.has(tld)) {
        return { kind: "keyword", query: trimmed };
      }
    }

    return { kind: "url", query: `https://${trimmed}` };
  } catch {
    return { kind: "keyword", query: trimmed };
  }
}

export interface ParsedTimestampParts {
  year: number;
  month: number;
  day: number;
  ms: number;
  rwpTs: string;
}

export function parseCaptureTimestamp(ts: string): ParsedTimestampParts | null {
  if (typeof ts !== "string") {
    return null;
  }
  const trimmed = ts.trim();
  if (!trimmed) {
    return null;
  }

  // Compact 14-digit Wayback/CDX timestamp: YYYYMMDDHHmmss
  const compactMatch = /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$/.exec(
    trimmed,
  );
  if (compactMatch) {
    const year = Number(compactMatch[1]);
    const month = Number(compactMatch[2]);
    const day = Number(compactMatch[3]);
    const hour = Number(compactMatch[4]);
    const minute = Number(compactMatch[5]);
    const second = Number(compactMatch[6]);
    const ms = Date.UTC(year, month - 1, day, hour, minute, second);
    const d = new Date(ms);
    if (
      d.getUTCFullYear() !== year ||
      d.getUTCMonth() + 1 !== month ||
      d.getUTCDate() !== day ||
      d.getUTCHours() !== hour ||
      d.getUTCMinutes() !== minute ||
      d.getUTCSeconds() !== second
    ) {
      return null;
    }
    return {
      year,
      month,
      day,
      ms,
      rwpTs: trimmed,
    };
  }

  // Validate the local calendar before applying an offset. Date.parse alone
  // rolls invalid month ends and 24:00 into a different capture day.
  const iso =
    /^(\d{4}-\d{2}-\d{2})(?:[Tt ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)([Zz]|[+-]\d{2}:?\d{2})?)?$/.exec(
      trimmed,
    );
  if (!iso) return null;
  const [, datePart, timePart, tzPart] = iso as (string | undefined)[];
  if (!datePart || timePart?.startsWith("24:")) return null;
  const calendar = new Date(datePart + "T00:00:00Z");
  if (
    !Number.isFinite(calendar.getTime()) ||
    calendar.toISOString().slice(0, 10) !== datePart
  ) {
    return null;
  }
  const isoInput = datePart + "T" + (timePart || "00:00:00") + (tzPart || "Z");
  const ms = Date.parse(isoInput);
  if (!Number.isFinite(ms)) {
    return null;
  }
  const date = new Date(ms);
  const pad2 = (n: number) => String(n).padStart(2, "0");
  const year = date.getUTCFullYear();
  const month = date.getUTCMonth() + 1;
  const day = date.getUTCDate();
  const rwpTs =
    String(year) +
    pad2(month) +
    pad2(day) +
    pad2(date.getUTCHours()) +
    pad2(date.getUTCMinutes()) +
    pad2(date.getUTCSeconds());

  return {
    year,
    month,
    day,
    ms,
    rwpTs,
  };
}

export function formatRwpDeepLinkTimestamp(
  ts?: string | null,
): string | undefined {
  if (typeof ts !== "string") {
    return undefined;
  }
  const trimmed = ts.trim();
  if (!trimmed) {
    return undefined;
  }
  return parseCaptureTimestamp(trimmed)?.rwpTs;
}

export function groupCapturesByYearMonth<T extends { ts: string }>(
  items: readonly T[],
): YearCaptureGroup<T>[] {
  if (!Array.isArray(items as unknown) || items.length === 0) {
    return [];
  }

  const yearMap = new Map<number, Map<number, { item: T; ms: number }[]>>();

  for (const item of items) {
    const entry = item as T | null | undefined;
    if (!entry || typeof entry.ts !== "string") {
      continue;
    }
    const parsed = parseCaptureTimestamp(entry.ts);
    if (!parsed) {
      continue;
    }
    let monthMap = yearMap.get(parsed.year);
    if (!monthMap) {
      monthMap = new Map();
      yearMap.set(parsed.year, monthMap);
    }
    let list = monthMap.get(parsed.month);
    if (!list) {
      list = [];
      monthMap.set(parsed.month, list);
    }
    list.push({ item, ms: parsed.ms });
  }

  const years = Array.from(yearMap.keys()).sort((a, b) => b - a);
  return years.map((year) => {
    const monthMap = yearMap.get(year)!;
    const months = Array.from(monthMap.keys())
      .sort((a, b) => b - a)
      .map((month) => {
        const entries = monthMap.get(month)!;
        entries.sort((a, b) => {
          if (b.ms !== a.ms) {
            return b.ms - a.ms;
          }
          return b.item.ts.localeCompare(a.item.ts);
        });
        return {
          month,
          count: entries.length,
          items: entries.map((entry) => entry.item),
        };
      });

    const count = months.reduce((sum, m) => sum + m.count, 0);
    return {
      year,
      count,
      months,
    };
  });
}

export function buildReplayUrl(
  orgSlug: string,
  collSlug: string,
  url: string,
  ts?: string,
): string {
  const safeOrg = encodeURIComponent(orgSlug.trim());
  const safeColl = encodeURIComponent(collSlug.trim());
  const base = `/explore/${safeOrg}/collections/${safeColl}/replay`;

  const cleanUrl = typeof url === "string" ? url.trim() : "";
  if (!cleanUrl) {
    return base;
  }

  const hashParams = new URLSearchParams();
  hashParams.set("url", cleanUrl);
  const rwpTs = formatRwpDeepLinkTimestamp(ts);
  if (rwpTs) {
    hashParams.set("ts", rwpTs);
  }
  return `${base}#${hashParams.toString()}`;
}

export function buildCollectionHref(orgSlug: string, collSlug: string): string {
  return `/explore/${encodeURIComponent(orgSlug.trim())}/collections/${encodeURIComponent(collSlug.trim())}`;
}

/** Uploaded cover image, served without exposing a signed storage URL. */
export function buildCollectionThumbnailUrl(
  orgSlug: string,
  collSlug: string,
  modified?: string | null,
): string {
  const path = `/api/public/orgs/${encodeURIComponent(orgSlug)}/collections/${encodeURIComponent(collSlug)}/thumbnail`;
  return modified ? `${path}?v=${encodeURIComponent(modified)}` : path;
}

export function buildPublicSearchHref(
  input: string,
  options?: { prefix?: boolean },
): string {
  const classified = classifySearchQuery(input);
  if (!classified.query) {
    return "/search";
  }
  const params = new URLSearchParams();
  if (classified.kind === "url") {
    params.set("url", classified.query);
    if (options?.prefix) {
      params.set("prefix", "1");
    }
  } else {
    params.set("q", classified.query);
  }
  return `/search?${params.toString()}`;
}

function isTruthyPrefix(value: PortalPageHrefParams["prefix"]): boolean {
  return value === true || value === 1 || value === "1";
}

function parsePositiveInt(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isInteger(value) && value >= 1 ? value : null;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!/^\d+$/.test(trimmed)) {
      return null;
    }
    const parsed = Number(trimmed);
    return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : null;
  }
  return null;
}

export function buildPortalPageHref(params: PortalPageHrefParams = {}): string {
  let target: "/" | "/search" | "/collections";
  if (params.path === "portal" || params.path === "/") {
    target = "/";
  } else if (params.path === "collections" || params.path === "/collections") {
    target = "/collections";
  } else if (params.path === "search" || params.path === "/search") {
    target = "/search";
  } else if (
    (params.org !== undefined || params.sort !== undefined) &&
    params.url === undefined
  ) {
    target = "/collections";
  } else {
    target = "/search";
  }

  if (target === "/") {
    return "/";
  }

  const qs = new URLSearchParams();

  if (target === "/collections") {
    const q = typeof params.q === "string" ? params.q.trim() : "";
    const org = typeof params.org === "string" ? params.org.trim() : "";
    const sort =
      params.sort === "name" || params.sort === "modified" ? params.sort : "";
    const page = parsePositiveInt(params.page);

    if (q) {
      qs.set("q", q);
    }
    if (org) {
      qs.set("org", org);
    }
    if (sort) {
      qs.set("sort", sort);
    }
    if (page && page > 1) {
      qs.set("page", String(page));
    }
  } else {
    const url = typeof params.url === "string" ? params.url.trim() : "";
    const q = typeof params.q === "string" ? params.q.trim() : "";
    const year = parsePositiveInt(params.year);
    const page = parsePositiveInt(params.page);

    if (url) {
      qs.set("url", url);
      if (isTruthyPrefix(params.prefix)) {
        qs.set("prefix", "1");
      }
      if (year) {
        qs.set("year", String(year));
      }
    } else if (q) {
      qs.set("q", q);
    }
    if ((url || q) && page && page > 1) qs.set("page", String(page));
  }

  const encoded = qs.toString();
  return encoded ? `${target}?${encoded}` : target;
}

export function parseSearchPageParams(search: string): ParsedSearchPageParams {
  const raw = typeof search === "string" ? search : "";
  const qs = new URLSearchParams(raw.startsWith("?") ? raw.slice(1) : raw);

  const url = (qs.get("url") ?? "").trim();
  const q = (qs.get("q") ?? "").trim();
  const scope = (qs.get("scope") ?? "").trim().toLowerCase();
  const prefixRaw = (qs.get("prefix") ?? "").trim().toLowerCase();
  const prefix = prefixRaw === "1" || prefixRaw === "true";
  const year = parsePositiveInt(qs.get("year"));
  const page = parsePositiveInt(qs.get("page")) ?? 1;

  if (url) {
    return { mode: "url", url, prefix, year, q: "", page };
  }
  if (q) {
    return {
      mode: scope === "all" ? "all" : "keyword",
      url: "",
      prefix: false,
      year: null,
      q,
      page,
    };
  }
  return { mode: "idle", url: "", prefix, year: null, q: "", page: 1 };
}

export function parseCollectionsPageParams(
  search: string,
): ParsedCollectionsPageParams {
  const raw = typeof search === "string" ? search : "";
  const qs = new URLSearchParams(raw.startsWith("?") ? raw.slice(1) : raw);

  const q = (qs.get("q") ?? "").trim();
  const org = (qs.get("org") ?? "").trim();
  const sortRaw = (qs.get("sort") ?? "").trim();
  const sort: PublicCollectionsSort = sortRaw === "name" ? "name" : "modified";
  const page = parsePositiveInt(qs.get("page")) ?? 1;

  return { q, org, sort, page };
}

export function buildPublicCapturesApiUrl(params: {
  url: string;
  page?: number;
  prefix?: boolean;
  year?: number | null;
}): string {
  const qs = new URLSearchParams();
  qs.set("url", params.url.trim());
  const page = parsePositiveInt(params.page) ?? 1;
  if (page > 1) qs.set("page", String(page));
  if (params.prefix) {
    qs.set("prefix", "1");
  }
  if (params.year && Number.isInteger(params.year) && params.year >= 1) {
    qs.set("year", String(params.year));
  }
  return `/api/sd/public/captures?${qs.toString()}`;
}

export function buildPublicSearchApiUrl(params: {
  q: string;
  page?: number;
}): string {
  const qs = new URLSearchParams();
  qs.set("q", params.q.trim());
  const page = parsePositiveInt(params.page) ?? 1;
  qs.set("page", String(page));
  return `/api/sd/public/search?${qs.toString()}`;
}

export function buildPublicCollectionsApiUrl(params: {
  q?: string;
  org?: string;
  sort?: PublicCollectionsSort;
  page?: number;
}): string {
  const qs = new URLSearchParams();
  if (params.q?.trim()) {
    qs.set("q", params.q.trim());
  }
  if (params.org?.trim()) {
    qs.set("org", params.org.trim());
  }
  qs.set("sort", params.sort === "name" ? "name" : "modified");
  const page = parsePositiveInt(params.page) ?? 1;
  qs.set("page", String(page));
  return `/api/sd/public/collections?${qs.toString()}`;
}

export function resolveCollectionOrgSlug(
  coll:
    | Pick<PortalCollectionSummary, "orgSlug" | "oid">
    | PublicCaptureCollectionRef,
): string {
  if (coll.orgSlug?.trim()) {
    return coll.orgSlug.trim();
  }
  return (coll.oid ?? "").trim();
}
