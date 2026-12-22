import { localized, msg, str } from "@lit/localize";
import type { SlSwitch } from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";
import { repeat } from "lit/directives/repeat.js";

import { mediaErrorText } from "./media-errors";
import {
  inferMediaFormatFromFilename,
  type MediaFormat,
  type MediaIngestReceipt,
} from "./media-helpers";
import {
  MediaUploadError,
  titleFromFilename,
  uploadMedia,
  type MediaTransport,
} from "./media-upload";
import { formatStorageBytes } from "./storage-form";

import { BtrixElement } from "@/classes/BtrixElement";
import { isApiError } from "@/utils/api";

type QueueItem = {
  key: number;
  file: File;
  format: MediaFormat | null;
  orgId: string;
  /** The record that gets this file, instead of a new one */
  replaces?: { id: string; title: string };
  publish: boolean;
  state: "waiting" | "sending" | "checking" | "done" | "same" | "failed";
  sent: number;
  error?: string;
  /** The file has arrived, but its title may still be missing */
  receipt?: MediaIngestReceipt;
  abort: AbortController;
};

export type MediaUploadedDetail = { orgId: string; page: number };

/**
 * Uploads books and audio one after another, with progress.
 *
 * @fires btrix-media-uploaded
 */
@customElement("btrix-sd-media-uploader")
@localized()
export class SdMediaUploader extends BtrixElement {
  @property({ type: String }) mediaOrgId = "";

  @state() private queue: QueueItem[] = [];
  @state() private publish = false;

  private running = false;
  private nextKey = 0;

  connectedCallback() {
    super.connectedCallback();
    window.addEventListener("beforeunload", this.onLeave);
  }

  disconnectedCallback() {
    window.removeEventListener("beforeunload", this.onLeave);
    for (const item of this.queue) item.abort.abort();
    super.disconnectedCallback();
  }

  private get busy() {
    return this.queue.some((item) =>
      ["waiting", "sending", "checking"].includes(item.state),
    );
  }

  private readonly onLeave = (e: BeforeUnloadEvent) => {
    if (this.busy) e.preventDefault();
  };

  /** Add files to the list. With `replaces`, the file takes its place. */
  add(files: Iterable<File>, replaces?: QueueItem["replaces"]) {
    const items = Array.from(files, (file): QueueItem => {
      const format = inferMediaFormatFromFilename(file.name);
      const error = !format
        ? "unknown_format"
        : file.size
          ? undefined
          : "invalid_media";
      return {
        key: this.nextKey++,
        file,
        format,
        orgId: this.mediaOrgId,
        replaces,
        publish: this.publish && !replaces,
        state: error ? "failed" : "waiting",
        sent: 0,
        error: error && mediaErrorText(new MediaUploadError(error)),
        abort: new AbortController(),
      };
    });
    this.queue = [...this.queue, ...items];
    void this.run();
  }

  private patch(item: QueueItem, changes: Partial<QueueItem>) {
    Object.assign(item, changes);
    this.requestUpdate();
  }

  private readonly transport: MediaTransport = {
    json: async <T>(method: string, path: string, body?: unknown) => {
      try {
        return (await this.api.fetch(path, {
          method,
          body: body === undefined ? undefined : JSON.stringify(body),
        })) as T;
      } catch (err) {
        if (!isApiError(err)) throw new MediaUploadError("network");
        throw new MediaUploadError(
          typeof err.errorCode === "string" ? err.errorCode : err.message,
          err.statusCode,
        );
      }
    },
    part: async (path, data, onProgress, signal) =>
      new Promise<void>((resolve, reject) => {
        // fetch() can't report how much of a request was sent
        const xhr = new XMLHttpRequest();
        const stop = () => xhr.abort();
        signal.addEventListener("abort", stop);
        xhr.open("PUT", `/api${path}`);
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        for (const [name, value] of Object.entries(
          this.authState?.headers ?? {},
        )) {
          xhr.setRequestHeader(name, value);
        }
        xhr.upload.onprogress = (e) => onProgress(e.loaded);
        xhr.onloadend = () => {
          signal.removeEventListener("abort", stop);
          if (xhr.status >= 200 && xhr.status < 300) {
            resolve();
            return;
          }
          let code = xhr.status ? "storage_unavailable" : "network";
          try {
            const { detail } = JSON.parse(xhr.responseText) as {
              detail?: unknown;
            };
            if (typeof detail === "string") code = detail;
          } catch {
            // A proxy answered instead of the server
          }
          reject(new MediaUploadError(code, xhr.status));
        };
        xhr.send(data);
      }),
  };

  private async run() {
    if (this.running) return;
    this.running = true;
    try {
      for (;;) {
        const item = this.queue.find(({ state }) => state === "waiting");
        if (!item) break;
        await this.send(item);
      }
    } finally {
      this.running = false;
    }
  }

  private async send(item: QueueItem) {
    const { file, format, orgId, replaces } = item;
    this.patch(item, { state: "sending", sent: 0 });
    let receipt = item.receipt;
    try {
      receipt ??= await uploadMedia(
        {
          file,
          format: format!,
          orgId,
          replaces: replaces?.id,
          signal: item.abort.signal,
          onProgress: (sent) =>
            this.patch(item, {
              sent,
              state: sent >= file.size ? "checking" : "sending",
            }),
        },
        this.transport,
      );
      item.receipt = receipt;
      if (!receipt.existing && !replaces) {
        await this.transport.json(
          "PUT",
          `/sd/media/${encodeURIComponent(orgId)}/files/${encodeURIComponent(receipt.id)}`,
          {
            title: titleFromFilename(file.name),
            authors: [],
            description: "",
            public: item.publish,
            allowDownload: false,
          },
        );
      }
    } catch (err) {
      if (item.abort.signal.aborted) {
        this.queue = this.queue.filter((other) => other !== item);
      } else {
        this.patch(item, { state: "failed", error: mediaErrorText(err) });
      }
      return;
    }
    this.patch(item, { state: receipt.existing ? "same" : "done" });
    this.dispatchEvent(
      new CustomEvent<MediaUploadedDetail>("btrix-media-uploaded", {
        detail: { orgId, page: receipt.page },
      }),
    );
  }

  render() {
    return html`
      <section
        class="mt-5 rounded-lg border border-neutral-200 bg-neutral-50 p-4"
      >
        <h2 class="text-base font-medium text-neutral-900">
          ${msg("Upload books and audio")}
        </h2>
        <p class="mt-1 text-xs text-neutral-600">
          ${msg(
            "PDF, EPUB, MP3 or M4B. Choose several files at once if you like. The file name becomes the title, which you can change below.",
          )}
        </p>
        <div class="mt-3 flex flex-wrap items-center gap-4">
          <label class="sr-only" for="files">${msg("Files")}</label>
          <input
            id="files"
            type="file"
            multiple
            accept=".pdf,.epub,.mp3,.m4b"
            class="block min-w-56 flex-1 text-sm text-neutral-700"
            ?disabled=${!this.mediaOrgId}
            @change=${(e: Event) => {
              const input = e.currentTarget as HTMLInputElement;
              this.add(input.files ?? []);
              input.value = "";
            }}
          />
          <sl-switch
            ?checked=${this.publish}
            @sl-change=${(e: Event) => {
              this.publish = (e.target as SlSwitch).checked;
            }}
          >
            ${msg("Publish right after upload")}
          </sl-switch>
        </div>
        ${this.queue.length
          ? html`<ul class="mt-4 space-y-2">
                ${repeat(this.queue, ({ key }) => key, this.renderItem)}
              </ul>
              ${this.busy
                ? html`<p class="mt-3 text-xs text-neutral-600">
                    ${msg("Keep this page open until the uploads are done.")}
                  </p>`
                : html`<sl-button
                    class="mt-3"
                    size="small"
                    @click=${() => (this.queue = [])}
                  >
                    ${msg("Clear list")}
                  </sl-button>`}`
          : nothing}
      </section>
    `;
  }

  private readonly renderItem = (item: QueueItem) => {
    const percent = Math.floor((item.sent / (item.file.size || 1)) * 100);
    const label = {
      waiting: msg("Waiting"),
      sending: `${percent}%`,
      checking: msg("Checking the file…"),
      done: item.replaces ? msg("Replaced") : msg("Uploaded"),
      same: msg("Already in the library"),
      failed: item.error ?? msg("Upload failed."),
    }[item.state];
    return html`<li class="rounded-lg border border-neutral-200 bg-white p-3">
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
        <span class="min-w-0 flex-1 break-words font-medium text-neutral-900">
          ${item.replaces
            ? msg(str`${item.file.name} replaces “${item.replaces.title}”`)
            : item.file.name}
        </span>
        <span class="text-xs text-neutral-600"
          >${formatStorageBytes(item.file.size)}</span
        >
        <span
          aria-live=${item.state === "sending" ? "off" : "polite"}
          class=${item.state === "failed"
            ? "text-danger-700"
            : item.state === "done"
              ? "text-success-700"
              : "text-neutral-600"}
          >${label}</span
        >
        ${item.state === "waiting" || item.state === "sending"
          ? html`<sl-button
              size="small"
              @click=${() => {
                item.abort.abort();
                if (item.state === "waiting") {
                  this.queue = this.queue.filter((other) => other !== item);
                }
              }}
            >
              ${msg("Cancel")}
            </sl-button>`
          : nothing}
        ${item.state === "failed" && item.format && item.file.size
          ? html`<sl-button
              size="small"
              @click=${() => {
                item.state = "waiting";
                this.requestUpdate();
                void this.run();
              }}
            >
              ${msg("Retry")}
            </sl-button>`
          : nothing}
      </div>
      ${item.state === "sending" || item.state === "checking"
        ? html`<sl-progress-bar
            class="mt-2"
            style="--height: 6px"
            value=${percent}
            ?indeterminate=${item.state === "checking"}
            label=${item.file.name}
          ></sl-progress-bar>`
        : nothing}
    </li>`;
  };
}

declare global {
  interface HTMLElementTagNameMap {
    "btrix-sd-media-uploader": SdMediaUploader;
  }
}
