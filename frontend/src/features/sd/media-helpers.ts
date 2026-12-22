export type MediaKind = "ebook" | "audiobook";
export type MediaFormat = "pdf" | "epub" | "mp3" | "m4b";

export interface MediaLibraryLinks {
  ebook: string | null;
  audiobook: string | null;
}

export interface MediaPublication {
  title: string;
  authors: string[];
  description: string;
  public: boolean;
  allowDownload: boolean;
}

export interface MediaAdminFileItem {
  id: string;
  kind: MediaKind;
  format: MediaFormat;
  size: number;
  hash?: string | null;
  created?: string | null;
  publication?: Partial<MediaPublication> | null;
  /** Imported from Calibre or Audiobookshelf, which own the file */
  managed?: boolean;
}

export interface MediaAdminListResponse {
  items: MediaAdminFileItem[];
  page: number;
  pageSize: number;
  total: number;
}

export interface MediaIngestReceipt {
  id: string;
  existing: boolean;
  page: number;
}

export const MEDIA_FORMATS: readonly MediaFormat[] = [
  "pdf",
  "epub",
  "mp3",
  "m4b",
];

function hasDisallowedLibraryChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const ch = value[i];
    const code = value.charCodeAt(i);
    if (
      code <= 0x1f ||
      code === 0x7f ||
      ch === "\\" ||
      ch === "?" ||
      ch === "#" ||
      /\s/.test(ch)
    ) {
      return true;
    }
  }
  return false;
}

export function validateLibraryLink(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  if (
    trimmed.length > 1024 ||
    trimmed.startsWith("//") ||
    hasDisallowedLibraryChars(trimmed)
  ) {
    return "invalid_library_url";
  }
  if (trimmed.startsWith("/")) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (
      parsed.protocol !== "https:" ||
      !parsed.hostname ||
      parsed.username.length > 0 ||
      parsed.password.length > 0 ||
      /:0(?:\/|$)/.test(trimmed.slice(parsed.protocol.length + 2))
    ) {
      return "invalid_library_url";
    }
    return null;
  } catch {
    return "invalid_library_url";
  }
}

export function buildLibraryLinksUpdate(
  ebookRaw: string,
  audiobookRaw: string,
): MediaLibraryLinks {
  const ebookErr = validateLibraryLink(ebookRaw);
  if (ebookErr) {
    throw new Error(ebookErr);
  }
  const audioErr = validateLibraryLink(audiobookRaw);
  if (audioErr) {
    throw new Error(audioErr);
  }
  return {
    ebook: ebookRaw.trim() || null,
    audiobook: audiobookRaw.trim() || null,
  };
}

export function inferMediaFormatFromFilename(name: string): MediaFormat | null {
  const lower = name.trim().toLowerCase();
  if (lower.endsWith(".pdf")) return "pdf";
  if (lower.endsWith(".epub")) return "epub";
  if (lower.endsWith(".mp3")) return "mp3";
  if (lower.endsWith(".m4b")) return "m4b";
  return null;
}

export function parseAuthorsText(raw: string): string[] {
  const seen = new Set<string>();
  const authors: string[] = [];
  for (const part of raw.split(/[\n,]+/)) {
    const trimmed = part.trim();
    if (!trimmed || seen.has(trimmed)) {
      continue;
    }
    seen.add(trimmed);
    authors.push(trimmed);
  }
  return authors;
}

export interface PublicationFormInput {
  title: string;
  authorsText: string;
  description: string;
  public: boolean;
  allowDownload: boolean;
}

export function validatePublicationForm(input: PublicationFormInput): string[] {
  const errors: string[] = [];
  const title = input.title.trim();
  if (!title || title.length > 300) {
    errors.push("invalid_title");
  }
  const authors = parseAuthorsText(input.authorsText);
  if (authors.length > 32) {
    errors.push("too_many_authors");
  }
  if (authors.some((a) => a.length > 120)) {
    errors.push("invalid_author");
  }
  if (input.description.trim().length > 3000) {
    errors.push("invalid_description");
  }
  return errors;
}

export function buildPublicationPayload(
  input: PublicationFormInput,
): MediaPublication {
  const errors = validatePublicationForm(input);
  if (errors.length > 0) {
    throw new Error(errors[0]);
  }
  return {
    title: input.title.trim(),
    authors: parseAuthorsText(input.authorsText),
    description: input.description.trim(),
    public: Boolean(input.public),
    allowDownload: Boolean(input.allowDownload),
  };
}
