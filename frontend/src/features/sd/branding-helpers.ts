export type HomepageMode = "portal" | "login";

export const DEFAULT_SITE_NAME = "星梦档案馆";

export const TELEGRAM_CHANNEL_URL = "https://t.me/stardreamarchive";
/** Opens a direct message to the channel. */
export const TELEGRAM_DIRECT_URL = `${TELEGRAM_CHANNEL_URL}?direct`;

export type BrandingAssetKind = "favicon" | "logo" | "logoDark" | "displayFont";

export interface ExternalLink {
  id?: string;
  label: string;
  url: string;
  code?: string | null;
  note?: string | null;
}

export interface BrandingAssetMeta {
  url?: string | null;
  filename?: string | null;
  contentType?: string | null;
  sizeBytes?: number | null;
  updatedAt?: string | null;
}

export interface BrandingSettingsOut {
  siteName: string;
  titleTemplate: string;
  description: string;
  homepage: HomepageMode;
  portalIntro: string;
  footerText: string;
  sourceCodeUrl: string;
  portalFeaturedCollections: string[];
  faviconHash?: string | null;
  logoHash?: string | null;
  logoDarkHash?: string | null;
  displayFontHash?: string | null;
  faviconUrl?: string | null;
  logoUrl?: string | null;
  logoDarkUrl?: string | null;
  displayFontUrl?: string | null;
  favicon?: string | BrandingAssetMeta | null;
  logo?: string | BrandingAssetMeta | null;
  logoDark?: string | BrandingAssetMeta | null;
  displayFont?: string | BrandingAssetMeta | null;
  assets?: Partial<
    Record<BrandingAssetKind, string | BrandingAssetMeta | null>
  >;
}

export interface BrandingFormInput {
  siteName: string;
  titleTemplate: string;
  description: string;
  homepage: string;
  portalIntro: string;
  footerText: string;
  sourceCodeUrl: string;
  portalFeaturedCollections: readonly string[] | string;
}

export interface BrandingUpdateIn {
  siteName: string;
  titleTemplate: string;
  description: string;
  homepage: HomepageMode;
  portalIntro: string;
  footerText: string;
  sourceCodeUrl?: string;
  portalFeaturedCollections: string[];
}

export const MAX_EXTERNAL_LINKS = 10;
export const EXTERNAL_LINK_LABEL_MAX_LENGTH = 40;
export const EXTERNAL_LINK_URL_MAX_LENGTH = 2048;
export const EXTERNAL_LINK_CODE_MAX_LENGTH = 32;
export const EXTERNAL_LINK_NOTE_MAX_LENGTH = 200;

export const BRANDING_ASSET_LIMITS: Record<
  BrandingAssetKind,
  {
    maxBytes: number;
    extensions: readonly string[];
    mimeTypes: readonly string[];
  }
> = {
  favicon: {
    maxBytes: 256 * 1024,
    extensions: ["ico", "png", "svg"],
    mimeTypes: [
      "image/x-icon",
      "image/vnd.microsoft.icon",
      "image/png",
      "image/svg+xml",
    ],
  },
  logo: {
    maxBytes: 512 * 1024,
    extensions: ["png", "svg", "webp"],
    mimeTypes: ["image/png", "image/svg+xml", "image/webp"],
  },
  logoDark: {
    maxBytes: 512 * 1024,
    extensions: ["png", "svg", "webp"],
    mimeTypes: ["image/png", "image/svg+xml", "image/webp"],
  },
  displayFont: {
    maxBytes: 1024 * 1024,
    extensions: ["woff2", "otf", "ttf"],
    mimeTypes: [
      "font/woff2",
      "font/otf",
      "font/ttf",
      "application/font-woff2",
      "application/x-font-opentype",
      "application/x-font-ttf",
      "application/font-sfnt",
      "font/sfnt",
    ],
  },
};

function hasWhitespaceOrControl(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f || /\s/.test(value[i])) {
      return true;
    }
  }
  return false;
}

export function isValidHttpUrl(value: string): boolean {
  if (typeof value !== "string") {
    return false;
  }
  const trimmed = value.trim();
  if (!trimmed || hasWhitespaceOrControl(trimmed)) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return (
      (parsed.protocol === "http:" || parsed.protocol === "https:") &&
      parsed.hostname.length > 0
    );
  } catch {
    return false;
  }
}

export function parseFeaturedCollections(
  raw: readonly string[] | string,
): string[] {
  const entries = Array.isArray(raw)
    ? raw
    : typeof raw === "string"
      ? raw.split(/[\s,]+/)
      : [];
  const seen = new Set<string>();
  const result: string[] = [];
  for (const entry of entries) {
    if (typeof entry !== "string") {
      continue;
    }
    const trimmed = entry.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      result.push(trimmed);
    }
  }
  return result;
}

export function validateBrandingForm(input: BrandingFormInput): string[] {
  const errors: string[] = [];
  const siteName =
    typeof input.siteName === "string" ? input.siteName.trim() : "";
  const titleTemplate =
    typeof input.titleTemplate === "string" ? input.titleTemplate.trim() : "";
  const sourceCodeUrl =
    typeof input.sourceCodeUrl === "string" ? input.sourceCodeUrl.trim() : "";

  if (!siteName) {
    errors.push("branding_empty_site_name");
  }
  if (!titleTemplate) {
    errors.push("branding_empty_title_template");
  }
  if (input.homepage !== "portal" && input.homepage !== "login") {
    errors.push("branding_invalid_homepage");
  }
  if (sourceCodeUrl && !isValidHttpUrl(sourceCodeUrl)) {
    errors.push("branding_invalid_source_code_url");
  }

  return errors;
}

export function buildBrandingUpdate(form: BrandingFormInput): BrandingUpdateIn {
  const errors = validateBrandingForm(form);
  if (errors.length > 0) {
    throw new Error(errors[0]);
  }

  const homepage: HomepageMode =
    form.homepage === "portal" ? "portal" : "login";
  const sourceCodeUrl =
    typeof form.sourceCodeUrl === "string" ? form.sourceCodeUrl.trim() : "";

  const payload: BrandingUpdateIn = {
    siteName: form.siteName.trim(),
    titleTemplate: form.titleTemplate.trim(),
    description:
      typeof form.description === "string" ? form.description.trim() : "",
    homepage,
    portalIntro:
      typeof form.portalIntro === "string" ? form.portalIntro.trim() : "",
    footerText:
      typeof form.footerText === "string" ? form.footerText.trim() : "",
    portalFeaturedCollections: parseFeaturedCollections(
      form.portalFeaturedCollections,
    ),
  };

  // Never clear sourceCodeUrl; omit when blank so the server retains its existing value.
  if (sourceCodeUrl) {
    payload.sourceCodeUrl = sourceCodeUrl;
  }

  return payload;
}

function extractFileExtension(filename: string): string {
  if (typeof filename !== "string") {
    return "";
  }
  const trimmed = filename.trim();
  const lastDot = trimmed.lastIndexOf(".");
  if (lastDot <= 0 || lastDot === trimmed.length - 1) {
    return "";
  }
  return trimmed.slice(lastDot + 1).toLowerCase();
}

function normalizeMimeType(mimeType: string): string {
  if (typeof mimeType !== "string") {
    return "";
  }
  const base = mimeType.split(";", 1)[0];
  return base ? base.trim().toLowerCase() : "";
}

export function validateBrandingAssetFile(
  kind: BrandingAssetKind,
  sizeBytes: number,
  filename: string,
  mimeType: string,
): string[] {
  if (!(kind in BRANDING_ASSET_LIMITS)) {
    return ["branding_asset_invalid_kind"];
  }

  const spec = BRANDING_ASSET_LIMITS[kind];
  const errors: string[] = [];

  if (
    typeof sizeBytes !== "number" ||
    !Number.isFinite(sizeBytes) ||
    sizeBytes <= 0
  ) {
    errors.push("branding_asset_empty");
  } else if (sizeBytes > spec.maxBytes) {
    errors.push("branding_asset_too_large");
  }

  const ext = extractFileExtension(filename);
  const mime = normalizeMimeType(mimeType);
  const hasSpecificMime = Boolean(mime) && mime !== "application/octet-stream";

  const extValid = ext ? spec.extensions.includes(ext) : false;
  const mimeValid = hasSpecificMime ? spec.mimeTypes.includes(mime) : false;

  if (
    (!ext && !hasSpecificMime) ||
    (ext && !extValid) ||
    (hasSpecificMime && !mimeValid)
  ) {
    errors.push("branding_asset_invalid_type");
  }

  return errors;
}

export function formatBrandTitle(
  pageTitle: string,
  siteName: string,
  template: string,
): string {
  const safePage = typeof pageTitle === "string" ? pageTitle.trim() : "";
  const safeSiteName = typeof siteName === "string" ? siteName.trim() : "";
  const safeTemplate = typeof template === "string" ? template.trim() : "";

  if (!safeTemplate) {
    if (safePage && safeSiteName) {
      return `${safePage} – ${safeSiteName}`;
    }
    return safePage || safeSiteName;
  }

  if (!safePage) {
    return (
      safeSiteName ||
      safeTemplate
        .replace(/\{page\}/g, "")
        .replace(/\{siteName\}/g, "")
        .trim()
    );
  }

  // Single-pass replacement prevents double-interpolation if pageTitle contains "{siteName}".
  return safeTemplate
    .replace(/\{(page|siteName)\}/g, (_match, key: string) =>
      key === "page" ? safePage : safeSiteName,
    )
    .trim();
}

export function validateExternalLink(link: ExternalLink): string[] {
  const errors: string[] = [];
  const label = typeof link.label === "string" ? link.label.trim() : "";
  const url = typeof link.url === "string" ? link.url.trim() : "";
  const code = typeof link.code === "string" ? link.code.trim() : "";
  const note = typeof link.note === "string" ? link.note.trim() : "";

  if (!label) {
    errors.push("external_link_label_required");
  } else if (label.length > EXTERNAL_LINK_LABEL_MAX_LENGTH) {
    errors.push("external_link_label_too_long");
  }

  if (url.length > EXTERNAL_LINK_URL_MAX_LENGTH) {
    errors.push("external_link_url_too_long");
  }
  if (!url || !isValidHttpUrl(url)) {
    errors.push("external_link_invalid_url");
  }

  if (code.length > EXTERNAL_LINK_CODE_MAX_LENGTH) {
    errors.push("external_link_code_too_long");
  }

  if (note.length > EXTERNAL_LINK_NOTE_MAX_LENGTH) {
    errors.push("external_link_note_too_long");
  }

  return errors;
}

export function validateExternalLinks(
  links: readonly ExternalLink[],
): string[] {
  if (!Array.isArray(links as unknown)) {
    return ["external_links_invalid"];
  }

  const errors: string[] = [];
  const seen = new Set<string>();
  const addError = (code: string) => {
    if (!seen.has(code)) {
      seen.add(code);
      errors.push(code);
    }
  };

  if (links.length > MAX_EXTERNAL_LINKS) {
    addError("external_links_too_many");
  }

  for (const link of links) {
    for (const code of validateExternalLink(link)) {
      addError(code);
    }
  }

  return errors;
}

export function normalizeExternalLinks(
  links: readonly ExternalLink[],
): ExternalLink[] {
  const errors = validateExternalLinks(links);
  if (errors.length > 0) {
    throw new Error(errors[0]);
  }

  return links.map((link) => {
    const normalized: ExternalLink = {
      label: link.label.trim(),
      url: link.url.trim(),
    };
    const id = typeof link.id === "string" ? link.id.trim() : "";
    const code = typeof link.code === "string" ? link.code.trim() : "";
    const note = typeof link.note === "string" ? link.note.trim() : "";
    if (id) {
      normalized.id = id;
    }
    if (code) {
      normalized.code = code;
    }
    if (note) {
      normalized.note = note;
    }
    return normalized;
  });
}

export function resolveBrandingAssetUrl(
  branding: BrandingSettingsOut | null | undefined,
  kind: BrandingAssetKind,
): string | null {
  if (!branding) {
    return null;
  }

  const hashProp = `${kind}Hash` as const;
  const directHash = branding[hashProp];
  if (typeof directHash === "string" && directHash.trim()) {
    return `/api/sd/branding/${kind}?v=${encodeURIComponent(directHash.trim())}`;
  }

  const urlProp = `${kind}Url` as const;
  const directUrl = branding[urlProp];
  if (typeof directUrl === "string" && directUrl.trim()) {
    return directUrl.trim();
  }

  const raw = branding[kind] ?? branding.assets?.[kind];
  if (typeof raw === "string" && raw.trim()) {
    return raw.trim();
  }
  if (raw && typeof raw === "object") {
    if (typeof raw.url === "string" && raw.url.trim()) {
      return raw.url.trim();
    }
    if (raw.filename || raw.updatedAt || raw.sizeBytes) {
      return `/api/sd/branding/${kind}`;
    }
  }

  return null;
}
