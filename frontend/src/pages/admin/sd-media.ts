import { localized, msg, str } from "@lit/localize";
import type {
  SlInputEvent,
  SlSelectEvent,
  SlSwitch,
} from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, query, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import needLogin from "@/decorators/needLogin";
import { mediaErrorText } from "@/features/sd/media-errors";
import {
  buildLibraryLinksUpdate,
  buildPublicationPayload,
  type MediaAdminFileItem,
  type MediaAdminListResponse,
  type MediaLibraryLinks,
} from "@/features/sd/media-helpers";
import { replacementFormats } from "@/features/sd/media-upload";
import type {
  MediaUploadedDetail,
  SdMediaUploader,
} from "@/features/sd/media-uploader";
import { formatStorageBytes } from "@/features/sd/storage-form";
import type { APIPaginatedList } from "@/types/api";
import type { OrgData } from "@/utils/orgs";

import "@/features/sd/admin-tabs";
import "@/features/sd/media-uploader";

@customElement("btrix-sd-media")
@localized()
@needLogin
export class SdMediaPage extends BtrixElement {
  @state() private ebookLink = "";
  @state() private audiobookLink = "";
  @state() private isLoadingServices = false;
  @state() private hasLoadedServices = false;
  @state() private isSavingServices = false;
  @state() private servicesError: string | null = null;

  @state() private orgs: OrgData[] = [];
  @state() private selectedOrgId = "";
  @state() private isLoadingOrgs = false;

  @state() private filesPage: MediaAdminListResponse | null = null;
  @state() private currentPage = 1;
  @state() private isLoadingFiles = false;
  @state() private filesError: string | null = null;

  @state() private replacingItem: MediaAdminFileItem | null = null;
  @state() private replacement: File | null = null;
  @state() private deletingItem: MediaAdminFileItem | null = null;
  @state() private deleteError: string | null = null;
  @state() private isDeleting = false;

  @query("btrix-sd-media-uploader")
  private readonly uploader?: SdMediaUploader | null;

  @state() private editingItem: MediaAdminFileItem | null = null;
  @state() private editTitle = "";
  @state() private editAuthorsText = "";
  @state() private editDescription = "";
  @state() private editPublic = false;
  @state() private editAllowDownload = false;
  @state() private editError: string | null = null;
  @state() private isSavingPublication = false;

  private filesRequest = 0;

  connectedCallback() {
    super.connectedCallback();
    void this.loadInitialData();
  }

  private async loadInitialData() {
    await Promise.all([this.fetchServices(), this.fetchOrgs()]);
  }

  /** Saving before the first successful load would clear the stored links. */
  private get areServicesLocked() {
    return (
      this.isLoadingServices || this.isSavingServices || !this.hasLoadedServices
    );
  }

  private async fetchServices() {
    this.isLoadingServices = true;
    this.servicesError = null;
    try {
      const data =
        await this.api.fetch<MediaLibraryLinks>("/sd/media/services");
      this.ebookLink = data.ebook ?? "";
      this.audiobookLink = data.audiobook ?? "";
      this.hasLoadedServices = true;
    } catch (err) {
      this.servicesError = mediaErrorText(err);
    } finally {
      this.isLoadingServices = false;
    }
  }

  private async saveServices(e: SubmitEvent) {
    e.preventDefault();
    this.servicesError = null;
    let payload: MediaLibraryLinks;
    try {
      payload = buildLibraryLinksUpdate(this.ebookLink, this.audiobookLink);
    } catch (err) {
      this.servicesError = mediaErrorText(err);
      return;
    }
    this.isSavingServices = true;
    try {
      const saved = await this.api.fetch<MediaLibraryLinks>(
        "/sd/media/services",
        {
          method: "PUT",
          body: JSON.stringify(payload),
        },
      );
      this.ebookLink = saved.ebook ?? "";
      this.audiobookLink = saved.audiobook ?? "";
      this.notify.toast({
        message: msg("External library links saved."),
        variant: "success",
      });
    } catch (err) {
      this.servicesError = mediaErrorText(err);
    } finally {
      this.isSavingServices = false;
    }
  }

  private async fetchOrgs() {
    this.isLoadingOrgs = true;
    try {
      const orgs = new Map<string, OrgData>();
      for (let page = 1; ; page++) {
        const data = await this.api.fetch<APIPaginatedList<OrgData>>(
          `/orgs?sortBy=name&pageSize=100&page=${page}`,
        );
        for (const org of data.items) {
          orgs.set(org.id, org);
        }
        if (!data.items.length || page * data.pageSize >= data.total) {
          break;
        }
      }
      this.orgs = Array.from(orgs.values());
      if (!this.selectedOrgId && this.orgs.length > 0) {
        this.selectedOrgId = this.orgs[0].id;
        this.currentPage = 1;
        void this.fetchFiles(this.selectedOrgId, 1);
      }
    } catch (err) {
      this.notify.toast({
        message: mediaErrorText(err),
        variant: "danger",
      });
    } finally {
      this.isLoadingOrgs = false;
    }
  }

  private async fetchFiles(orgId: string, page: number) {
    if (!orgId) {
      this.filesPage = null;
      return;
    }
    const request = ++this.filesRequest;
    this.isLoadingFiles = true;
    this.filesError = null;
    try {
      const data = await this.api.fetch<MediaAdminListResponse>(
        `/sd/media/${encodeURIComponent(orgId)}/files?page=${page}`,
      );
      if (request === this.filesRequest) {
        this.filesPage = data;
        this.currentPage = data.page;
      }
    } catch (err) {
      if (request === this.filesRequest) {
        this.filesError = mediaErrorText(err);
      }
    } finally {
      if (request === this.filesRequest) {
        this.isLoadingFiles = false;
      }
    }
  }

  private async deleteFile() {
    const target = this.deletingItem;
    if (!target) return;
    this.isDeleting = true;
    this.deleteError = null;
    try {
      await this.api.fetch(
        `/sd/media/${encodeURIComponent(this.selectedOrgId)}/files/${encodeURIComponent(target.id)}`,
        { method: "DELETE" },
      );
      this.deletingItem = null;
      this.notify.toast({
        message: msg(str`Deleted “${this.titleOf(target)}”.`),
        variant: "success",
      });
      // The last title of a page leaves an empty page behind
      const last = (this.filesPage?.items.length ?? 0) <= 1;
      await this.fetchFiles(
        this.selectedOrgId,
        Math.max(1, this.currentPage - (last ? 1 : 0)),
      );
    } catch (err) {
      this.deleteError = mediaErrorText(err);
    } finally {
      this.isDeleting = false;
    }
  }

  private titleOf(item: MediaAdminFileItem) {
    return item.publication?.title || item.id.slice(0, 8);
  }

  private openPublishDialog(item: MediaAdminFileItem) {
    this.editingItem = item;
    this.editTitle = item.publication?.title ?? "";
    this.editAuthorsText = (item.publication?.authors ?? []).join(", ");
    this.editDescription = item.publication?.description ?? "";
    this.editPublic = Boolean(item.publication?.public);
    this.editAllowDownload = Boolean(item.publication?.allowDownload);
    this.editError = null;
  }

  private closePublishDialog() {
    if (this.isSavingPublication) {
      return;
    }
    this.editingItem = null;
    this.editError = null;
  }

  private async savePublication(e: SubmitEvent) {
    e.preventDefault();
    const target = this.editingItem;
    if (!target || !this.selectedOrgId) {
      return;
    }
    this.editError = null;
    let payload;
    try {
      payload = buildPublicationPayload({
        title: this.editTitle,
        authorsText: this.editAuthorsText,
        description: this.editDescription,
        public: this.editPublic,
        allowDownload: this.editAllowDownload,
      });
    } catch (err) {
      this.editError = mediaErrorText(err);
      return;
    }
    this.isSavingPublication = true;
    try {
      await this.api.fetch(
        `/sd/media/${encodeURIComponent(this.selectedOrgId)}/files/${encodeURIComponent(target.id)}`,
        {
          method: "PUT",
          body: JSON.stringify(payload),
        },
      );
      this.editingItem = null;
      this.notify.toast({
        message: payload.public
          ? msg("Publication saved and visible in the library.")
          : msg("Publication saved as private."),
        variant: "success",
      });
      await this.fetchFiles(this.selectedOrgId, this.currentPage);
    } catch (err) {
      this.editError = mediaErrorText(err);
    } finally {
      this.isSavingPublication = false;
    }
  }

  render() {
    const items = this.filesPage?.items ?? [];
    const total = this.filesPage?.total ?? 0;
    const pageSize = this.filesPage?.pageSize ?? 20;
    const totalPages = Math.max(1, Math.ceil(total / pageSize));

    return html`
      <btrix-document-title
        title=${msg("Media library")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="media"></btrix-sd-admin-tabs>

      <main
        class="mx-auto box-border max-w-screen-desktop space-y-6 p-2 md:py-8"
      >
        <div>
          <h1 class="text-2xl font-semibold text-neutral-900">
            ${msg("Media library")}
          </h1>
          <p class="mt-1 text-sm text-neutral-600">
            ${msg(
              "Manage private e-book and audiobook files in the multi-S3 pool, review publication visibility, and configure Calibre-Web / Audiobookshelf links.",
            )}
          </p>
        </div>

        <section
          class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
        >
          <h2 class="text-lg font-medium text-neutral-900">
            ${msg("External library links")}
          </h2>
          <p class="mt-1 text-sm text-neutral-600">
            ${msg(
              "Optional public links shown on the e-books and audiobooks pages. Do not include tokens or passwords.",
            )}
          </p>
          ${this.servicesError
            ? html`<sl-alert variant="danger" open class="mt-3">
                ${this.servicesError}
              </sl-alert>`
            : nothing}
          <form
            class="mt-4 grid gap-4 md:grid-cols-2"
            @submit=${this.saveServices}
          >
            <sl-input
              label=${msg("Calibre-Web URL")}
              placeholder="https://books.example.com/"
              .value=${this.ebookLink}
              ?disabled=${this.areServicesLocked}
              @sl-input=${(e: SlInputEvent) => {
                this.ebookLink = (e.target as HTMLInputElement).value;
              }}
            ></sl-input>
            <sl-input
              label=${msg("Audiobookshelf URL")}
              placeholder="https://audio.example.com/"
              .value=${this.audiobookLink}
              ?disabled=${this.areServicesLocked}
              @sl-input=${(e: SlInputEvent) => {
                this.audiobookLink = (e.target as HTMLInputElement).value;
              }}
            ></sl-input>
            <div class="md:col-span-2">
              <sl-button
                type="submit"
                variant="primary"
                ?loading=${this.isSavingServices}
                ?disabled=${this.areServicesLocked}
              >
                ${msg("Save changes")}
              </sl-button>
            </div>
          </form>
        </section>

        <section
          class="rounded-lg border border-neutral-200 bg-white p-4 shadow-sm"
        >
          <div class="flex flex-wrap items-end justify-between gap-4">
            <div class="min-w-64 flex-1">
              <sl-select
                label=${msg("Organization")}
                .value=${this.selectedOrgId}
                ?disabled=${this.isLoadingOrgs || this.orgs.length === 0}
                @sl-change=${(e: SlSelectEvent) => {
                  const next = String(
                    (e.target as HTMLSelectElement).value || "",
                  );
                  if (next && next !== this.selectedOrgId) {
                    this.selectedOrgId = next;
                    this.currentPage = 1;
                    void this.fetchFiles(next, 1);
                  }
                }}
              >
                ${this.orgs.map(
                  (org) =>
                    html`<sl-option value=${org.id}>${org.name}</sl-option>`,
                )}
              </sl-select>
            </div>
            <sl-button
              type="button"
              size="small"
              ?loading=${this.isLoadingFiles}
              ?disabled=${!this.selectedOrgId}
              @click=${() =>
                void this.fetchFiles(this.selectedOrgId, this.currentPage)}
            >
              ${msg("Refresh")}
            </sl-button>
          </div>

          <btrix-sd-media-uploader
            .mediaOrgId=${this.selectedOrgId}
            @btrix-media-uploaded=${(e: CustomEvent<MediaUploadedDetail>) => {
              if (e.detail.orgId === this.selectedOrgId) {
                void this.fetchFiles(this.selectedOrgId, e.detail.page);
              }
            }}
          ></btrix-sd-media-uploader>

          <div class="mt-5">
            ${this.filesError
              ? html`<sl-alert variant="danger" open class="mb-3">
                  ${this.filesError}
                </sl-alert>`
              : nothing}
            ${this.isLoadingFiles && !this.filesPage
              ? html`<div class="py-8 text-center">
                  <sl-spinner></sl-spinner>
                </div>`
              : items.length === 0
                ? html`<p class="py-6 text-sm text-neutral-600">
                    ${msg("No media files in this organization.")}
                  </p>`
                : html`
                    <div class="overflow-x-auto">
                      <table
                        class="min-w-full divide-y divide-neutral-200 text-sm"
                      >
                        <thead>
                          <tr
                            class="text-left text-xs uppercase text-neutral-500"
                          >
                            <th class="px-3 py-2">${msg("Title")}</th>
                            <th class="px-3 py-2">${msg("Format")}</th>
                            <th class="px-3 py-2">${msg("Size")}</th>
                            <th class="px-3 py-2">${msg("Visibility")}</th>
                            <th class="px-3 py-2">${msg("Actions")}</th>
                          </tr>
                        </thead>
                        <tbody class="divide-y divide-neutral-100">
                          ${items.map((item) => {
                            const isPublic = Boolean(item.publication?.public);
                            const allowDownload = Boolean(
                              item.publication?.allowDownload,
                            );
                            const title = this.titleOf(item);
                            const authors =
                              item.publication?.authors?.join(", ") || "";
                            return html`
                              <tr>
                                <td class="px-3 py-3 align-top">
                                  <div class="font-medium text-neutral-900">
                                    ${title}
                                  </div>
                                  ${authors
                                    ? html`<div
                                        class="text-xs text-neutral-600"
                                      >
                                        ${authors}
                                      </div>`
                                    : nothing}
                                  <div
                                    class="font-mono text-xs text-neutral-500"
                                  >
                                    ${item.id}
                                  </div>
                                </td>
                                <td
                                  class="whitespace-nowrap px-3 py-3 align-top"
                                >
                                  <btrix-badge variant="neutral" outline>
                                    ${item.format.toUpperCase()}
                                  </btrix-badge>
                                </td>
                                <td
                                  class="whitespace-nowrap px-3 py-3 align-top font-mono text-xs text-neutral-700"
                                >
                                  ${formatStorageBytes(item.size)}
                                </td>
                                <td
                                  class="whitespace-nowrap px-3 py-3 align-top"
                                >
                                  <div class="flex flex-wrap gap-1">
                                    <btrix-badge
                                      variant=${isPublic ? "green" : "neutral"}
                                      outline
                                    >
                                      ${isPublic
                                        ? msg("Public")
                                        : msg("Private")}
                                    </btrix-badge>
                                    ${allowDownload
                                      ? html`<btrix-badge variant="sky" outline>
                                          ${msg("Downloadable")}
                                        </btrix-badge>`
                                      : nothing}
                                  </div>
                                </td>
                                <td
                                  class="whitespace-nowrap px-3 py-3 align-top"
                                >
                                  <div class="flex flex-wrap gap-2">
                                    <sl-button
                                      size="small"
                                      @click=${() =>
                                        this.openPublishDialog(item)}
                                    >
                                      ${msg("Edit publication")}
                                    </sl-button>
                                    ${item.managed
                                      ? html`<span
                                          class="max-w-48 self-center whitespace-normal text-xs text-neutral-600"
                                          >${msg(
                                            "Imported. Change the file in Calibre-Web or Audiobookshelf.",
                                          )}</span
                                        >`
                                      : html`<sl-button
                                            size="small"
                                            @click=${() => {
                                              this.replacement = null;
                                              this.replacingItem = item;
                                            }}
                                          >
                                            ${msg("Replace file")}
                                          </sl-button>
                                          <sl-button
                                            size="small"
                                            variant="danger"
                                            outline
                                            @click=${() => {
                                              this.deleteError = null;
                                              this.deletingItem = item;
                                            }}
                                          >
                                            ${msg("Delete")}
                                          </sl-button>`}
                                    ${isPublic
                                      ? html`<a
                                          class="self-center text-xs text-primary-700 underline"
                                          href=${item.format === "epub"
                                            ? `/library/read/${encodeURIComponent(item.id)}`
                                            : `/api/sd/public/media/${encodeURIComponent(item.id)}/content`}
                                          target="_blank"
                                          rel="noopener noreferrer"
                                        >
                                          ${msg("Open")}
                                        </a>`
                                      : nothing}
                                  </div>
                                </td>
                              </tr>
                            `;
                          })}
                        </tbody>
                      </table>
                    </div>
                    <div
                      class="mt-4 flex items-center justify-between text-sm text-neutral-600"
                    >
                      <span>${msg(str`Total: ${total}`)}</span>
                      <div class="flex gap-2">
                        <sl-button
                          size="small"
                          ?disabled=${this.currentPage <= 1 ||
                          this.isLoadingFiles}
                          @click=${() =>
                            void this.fetchFiles(
                              this.selectedOrgId,
                              this.currentPage - 1,
                            )}
                        >
                          ${msg("Previous")}
                        </sl-button>
                        <sl-button
                          size="small"
                          ?disabled=${this.currentPage >= totalPages ||
                          this.isLoadingFiles}
                          @click=${() =>
                            void this.fetchFiles(
                              this.selectedOrgId,
                              this.currentPage + 1,
                            )}
                        >
                          ${msg("Next")}
                        </sl-button>
                      </div>
                    </div>
                  `}
          </div>
        </section>
      </main>

      <sl-dialog
        label=${msg("Edit publication")}
        ?open=${this.editingItem !== null}
        @sl-request-close=${(e: Event) => {
          e.preventDefault();
          this.closePublishDialog();
        }}
        @sl-after-hide=${(e: Event) => {
          if (e.target === e.currentTarget && this.editingItem) {
            this.closePublishDialog();
          }
        }}
      >
        <form
          id="sd-media-pub-form"
          class="space-y-4"
          @submit=${this.savePublication}
        >
          ${this.editError
            ? html`<sl-alert variant="danger" open>${this.editError}</sl-alert>`
            : nothing}
          <sl-input
            label=${msg("Title")}
            maxlength="300"
            required
            .value=${this.editTitle}
            ?disabled=${this.isSavingPublication}
            @sl-input=${(e: SlInputEvent) => {
              this.editTitle = (e.target as HTMLInputElement).value;
            }}
          ></sl-input>
          <sl-input
            label=${msg("Authors")}
            help-text=${msg("Separate multiple authors with commas.")}
            .value=${this.editAuthorsText}
            ?disabled=${this.isSavingPublication}
            @sl-input=${(e: SlInputEvent) => {
              this.editAuthorsText = (e.target as HTMLInputElement).value;
            }}
          ></sl-input>
          <sl-textarea
            label=${msg("Description")}
            maxlength="3000"
            rows="3"
            .value=${this.editDescription}
            ?disabled=${this.isSavingPublication}
            @sl-input=${(e: SlInputEvent) => {
              this.editDescription = (e.target as HTMLTextAreaElement).value;
            }}
          ></sl-textarea>
          <div class="flex flex-col gap-2">
            <sl-switch
              ?checked=${this.editPublic}
              ?disabled=${this.isSavingPublication}
              @sl-change=${(e: Event) => {
                this.editPublic = (e.target as SlSwitch).checked;
              }}
            >
              ${msg("Publish in public library")}
            </sl-switch>
            <sl-switch
              ?checked=${this.editAllowDownload}
              ?disabled=${this.isSavingPublication}
              @sl-change=${(e: Event) => {
                this.editAllowDownload = (e.target as SlSwitch).checked;
              }}
            >
              ${msg("Allow download")}
            </sl-switch>
          </div>
        </form>
        <div slot="footer" class="flex justify-end gap-2">
          <sl-button
            type="button"
            ?disabled=${this.isSavingPublication}
            @click=${(e: Event) => {
              const dialog = (e.target as HTMLElement).closest("sl-dialog");
              void dialog?.hide();
              this.closePublishDialog();
            }}
          >
            ${msg("Cancel")}
          </sl-button>
          <sl-button
            type="submit"
            form="sd-media-pub-form"
            variant="primary"
            ?loading=${this.isSavingPublication}
          >
            ${msg("Save changes")}
          </sl-button>
        </div>
      </sl-dialog>
      ${this.renderReplaceDialog()} ${this.renderDeleteDialog()}
    `;
  }

  private renderReplaceDialog() {
    const item = this.replacingItem;
    const close = () => {
      this.replacingItem = null;
    };
    return html`<sl-dialog
      label=${msg("Replace file")}
      ?open=${item !== null}
      @sl-after-hide=${(e: Event) => {
        if (e.target === e.currentTarget) close();
      }}
    >
      ${item
        ? html`<p class="mb-4">
              ${msg(
                str`Choose the new file for “${this.titleOf(item)}”. Its link, title and visibility stay the same. The old file is deleted once the new one is ready.`,
              )}
            </p>
            <label class="sr-only" for="replacement">${msg("File")}</label>
            <input
              id="replacement"
              type="file"
              accept=${replacementFormats(item)
                .map((format) => `.${format}`)
                .join(",")}
              @change=${(e: Event) => {
                this.replacement =
                  (e.currentTarget as HTMLInputElement).files?.[0] ?? null;
              }}
            />`
        : nothing}
      <div slot="footer" class="flex justify-end gap-2">
        <sl-button @click=${close}>${msg("Cancel")}</sl-button>
        <sl-button
          variant="primary"
          ?disabled=${!this.replacement}
          @click=${() => {
            if (item && this.replacement) {
              this.uploader?.add([this.replacement], {
                id: item.id,
                title: this.titleOf(item),
              });
            }
            close();
          }}
        >
          ${msg("Replace file")}
        </sl-button>
      </div>
    </sl-dialog>`;
  }

  private renderDeleteDialog() {
    const item = this.deletingItem;
    const close = () => {
      if (!this.isDeleting) this.deletingItem = null;
    };
    return html`<sl-dialog
      label=${msg("Delete file")}
      ?open=${item !== null}
      @sl-request-close=${(e: Event) => {
        if (this.isDeleting) e.preventDefault();
      }}
      @sl-after-hide=${(e: Event) => {
        if (e.target === e.currentTarget) close();
      }}
    >
      ${this.deleteError
        ? html`<sl-alert variant="danger" open class="mb-4"
            >${this.deleteError}</sl-alert
          >`
        : nothing}
      ${item
        ? html`<p>
            ${msg(
              str`Delete “${this.titleOf(item)}” (${formatStorageBytes(item.size)}) and all of its copies? Visitors lose access at once. This cannot be undone.`,
            )}
          </p>`
        : nothing}
      <div slot="footer" class="flex justify-end gap-2">
        <sl-button ?disabled=${this.isDeleting} @click=${close}>
          ${msg("Cancel")}
        </sl-button>
        <sl-button
          variant="danger"
          ?loading=${this.isDeleting}
          @click=${async () => this.deleteFile()}
        >
          ${msg("Delete")}
        </sl-button>
      </div>
    </sl-dialog>`;
  }
}
