import type {
  MediaAdminFileItem,
  MediaFormat,
  MediaIngestReceipt,
} from "./media-helpers";

/** Sends a file in parts, because proxies limit the size and time of a request. */

export interface MediaUploadStatus {
  id: string;
  state: "open" | "finishing" | "done" | "failed";
  partSize: number;
  parts: number;
  received: number[];
  error: string | null;
  file: MediaIngestReceipt | null;
}

export class MediaUploadError extends Error {
  /** Error code from the server, or `network` */
  readonly code: string;
  readonly status: number;

  constructor(code: string, status = 0) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

export interface MediaTransport {
  json: <T>(method: string, path: string, body?: unknown) => Promise<T>;
  part: (
    path: string,
    data: Blob,
    onProgress: (sent: number) => void,
    signal: AbortSignal,
  ) => Promise<void>;
}

export interface MediaUploadOptions {
  file: Blob;
  format: MediaFormat;
  orgId: string;
  replaces?: string;
  signal: AbortSignal;
  /** Bytes sent so far. The whole size means that the server is checking. */
  onProgress: (sent: number) => void;
}

const RETRY_DELAYS = [1000, 3000, 8000, 15000];
const POLL_DELAY = 1000;

export const waitFor = async (ms: number) =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, ms);
  });

/** Lost connections and busy servers are worth another try. Refusals aren't. */
function canRetry(err: unknown) {
  const status = err instanceof MediaUploadError ? err.status : 0;
  return status === 0 || status === 408 || status === 429 || status >= 500;
}

export async function uploadMedia(
  { file, format, orgId, replaces, signal, onProgress }: MediaUploadOptions,
  transport: MediaTransport,
  wait: (ms: number) => Promise<void> = waitFor,
): Promise<MediaIngestReceipt> {
  const base = `/sd/media/${encodeURIComponent(orgId)}/uploads`;

  async function retry<T>(attempt: () => Promise<T>): Promise<T> {
    for (let i = 0; ; i++) {
      signal.throwIfAborted();
      try {
        return await attempt();
      } catch (err) {
        if (signal.aborted || i >= RETRY_DELAYS.length || !canRetry(err)) {
          throw err;
        }
        await wait(RETRY_DELAYS[i]);
      }
    }
  }

  const upload = await transport.json<MediaUploadStatus>("POST", base, {
    format,
    size: file.size,
    ...(replaces ? { replaces } : {}),
  });
  const path = `${base}/${upload.id}`;
  try {
    for (let number = 1; number <= upload.parts; number++) {
      const start = (number - 1) * upload.partSize;
      const data = file.slice(start, start + upload.partSize);
      await retry(async () =>
        transport.part(
          `${path}/parts/${number}`,
          data,
          (sent) => onProgress(start + Math.min(sent, data.size)),
          signal,
        ),
      );
      onProgress(start + data.size);
    }
  } catch (err) {
    // Otherwise the server drops it after a day
    void transport.json("DELETE", path).catch(() => undefined);
    throw err;
  }

  let status = await retry(async () =>
    transport.json<MediaUploadStatus>("POST", `${path}/complete`),
  );
  while (status.state === "open" || status.state === "finishing") {
    await wait(POLL_DELAY);
    status = await retry(async () =>
      transport.json<MediaUploadStatus>("GET", path),
    );
  }
  if (status.state === "failed" || !status.file) {
    throw new MediaUploadError(status.error || "storage_unavailable", 400);
  }
  return status.file;
}

/** A first title for a file: its name without the extension. */
export function titleFromFilename(name: string) {
  return (
    name
      .replace(/\.[^.]+$/, "")
      .replace(/_+/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 300) || name.slice(0, 300)
  );
}

/** Extensions that may take the place of this file. */
export function replacementFormats(
  item: Pick<MediaAdminFileItem, "kind">,
): MediaFormat[] {
  return item.kind === "ebook" ? ["pdf", "epub"] : ["mp3", "m4b"];
}
