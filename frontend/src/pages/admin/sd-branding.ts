import { localized, msg, str } from "@lit/localize";
import type {
  SlInputEvent,
  SlRadioGroup,
  SlSelectEvent,
} from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import needLogin from "@/decorators/needLogin";
import {
  BRANDING_ASSET_LIMITS,
  buildBrandingUpdate,
  formatBrandTitle,
  parseFeaturedCollections,
  resolveBrandingAssetUrl,
  validateBrandingAssetFile,
  validateBrandingForm,
  type BrandingAssetKind,
  type BrandingFormInput,
  type BrandingSettingsOut,
  type HomepageMode,
} from "@/features/sd/branding-helpers";
import type { PublicCollectionsResponse } from "@/features/sd/portal-helpers";
import { formatStorageBytes } from "@/features/sd/storage-form";
import { APIError, isApiError } from "@/utils/api";
import AuthService from "@/utils/AuthService";
import { AppStateService } from "@/utils/state";

import "@/features/sd/admin-tabs";

interface PublicCollectionOption {
  id: string;
  name: string;
  orgName: string;
}

const ASSET_KINDS: readonly BrandingAssetKind[] = [
  "favicon",
  "logo",
  "logoDark",
  "displayFont",
];

function emptyBrandingForm(): BrandingFormInput {
  return {
    siteName: "",
    titleTemplate: "{page} – {siteName}",
    description: "",
    homepage: "login",
    portalIntro: "",
    footerText: "",
    sourceCodeUrl: "",
    portalFeaturedCollections: "",
  };
}

function appendCacheBuster(url: string, version: number | undefined): string {
  if (!version || /[?&]v=/.test(url)) {
    return url;
  }
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}v=${version}`;
}

@customElement("btrix-sd-branding")
@localized()
@needLogin
export class SdBrandingPage extends BtrixElement {
  @state()
  private branding: BrandingSettingsOut | null = null;

  @state()
  private form: BrandingFormInput = emptyBrandingForm();

  @state()
  private featuredIdsText = "";

  @state()
  private publicCollections: PublicCollectionOption[] = [];

  @state()
  private isLoading = false;

  @state()
  private loadError: string | null = null;

  @state()
  private isSaving = false;

  @state()
  private saveError: string | null = null;

  @state()
  private saveSuccessMessage: string | null = null;

  @state()
  private busyAssetKinds: Partial<Record<BrandingAssetKind, boolean>> = {};

  @state()
  private assetErrors: Partial<Record<BrandingAssetKind, string>> = {};

  @state()
  private assetVersions: Partial<Record<BrandingAssetKind, number>> = {};

  private loadGeneration = 0;

  /** Until the first successful load the form holds defaults, and saving would
   * overwrite the real settings with them. */
  private get isFormLocked() {
    return this.isLoading || this.isSaving || !this.branding;
  }

  firstUpdated() {
    if (this.userInfo?.isSuperAdmin) {
      void this.loadInitialData();
    }
  }

  private async loadInitialData() {
    await Promise.all([this.fetchBranding(), this.fetchPublicCollections()]);
  }

  private async fetchBranding(options?: { silent?: boolean }) {
    const gen = ++this.loadGeneration;
    if (!options?.silent) {
      this.isLoading = true;
    }
    this.loadError = null;
    try {
      const data = await this.api.fetch<BrandingSettingsOut>("/sd/branding");
      if (gen !== this.loadGeneration) {
        return;
      }
      this.applyBrandingData(data);
    } catch (err) {
      if (gen !== this.loadGeneration) {
        return;
      }
      const formatted = this.formatError(err);
      if (!options?.silent) {
        this.loadError = formatted;
      } else {
        this.notify.toast({ message: formatted, variant: "danger" });
      }
    } finally {
      if (gen === this.loadGeneration) {
        this.isLoading = false;
      }
    }
  }

  private async fetchPublicCollections() {
    const maxPages = 5;
    try {
      const collected: PublicCollectionOption[] = [];
      const seenIds = new Set<string>();
      for (let page = 1; page <= maxPages; page++) {
        const res = await this.api.fetch<PublicCollectionsResponse>(
          `/sd/public/collections?page=${page}`,
        );
        const items = Array.isArray(res.items) ? res.items : [];
        for (const item of items) {
          if (!item.id || seenIds.has(item.id)) {
            continue;
          }
          seenIds.add(item.id);
          collected.push({
            id: item.id,
            name: item.name,
            orgName: item.orgName ?? "",
          });
        }
        const pageSize =
          typeof res.pageSize === "number" && res.pageSize > 0
            ? res.pageSize
            : items.length;
        const total = typeof res.total === "number" ? res.total : 0;
        if (items.length === 0 || pageSize === 0 || page * pageSize >= total) {
          break;
        }
      }
      this.publicCollections = collected;
    } catch {
      // Optional enrichment: manual UUID entry remains available if public listing is unavailable.
      this.publicCollections = [];
    }
  }

  private applyBrandingData(data: BrandingSettingsOut) {
    this.branding = data;
    const featured = Array.isArray(data.portalFeaturedCollections)
      ? data.portalFeaturedCollections
      : [];
    this.featuredIdsText = featured.join(", ");
    this.form = {
      siteName: data.siteName,
      titleTemplate: data.titleTemplate,
      description: data.description,
      homepage: data.homepage === "portal" ? "portal" : "login",
      portalIntro: data.portalIntro,
      footerText: data.footerText,
      sourceCodeUrl: data.sourceCodeUrl,
      portalFeaturedCollections: featured,
    };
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
      case "branding_empty_site_name":
        return msg("Site name is required.");
      case "branding_empty_title_template":
        return msg("Title template is required.");
      case "branding_invalid_source_code_url":
        return msg("Source code URL must be a valid http:// or https:// URL.");
      case "branding_invalid_homepage":
        return msg("Homepage mode must be either portal or login.");
      case "branding_asset_empty":
        return msg("Selected file is empty.");
      case "branding_asset_too_large":
        return msg("Selected file exceeds the maximum allowed size.");
      case "branding_asset_invalid_type":
        return msg("Unsupported file format for this branding asset.");
      case "branding_asset_invalid_kind":
      case "invalid_asset_kind":
        return msg("Unknown branding asset type.");
      case "featured_collection_not_public":
        return msg("All featured collections must exist and have public access.");
      case "empty_asset":
        return msg("Uploaded asset file is empty.");
      case "asset_too_large":
        return msg("Uploaded asset exceeds the maximum allowed size.");
      case "invalid_asset_format":
      case "invalid_asset_mime":
        return msg("Unsupported or invalid asset file format.");
      case "missing_asset_file":
        return msg("No asset file was received.");
      case "not_allowed":
        return msg("Superuser privileges are required.");
      default:
        return code || msg("Request failed.");
    }
  }

  private setAssetBusy(kind: BrandingAssetKind, busy: boolean) {
    this.busyAssetKinds = { ...this.busyAssetKinds, [kind]: busy };
  }

  private async onSubmitBranding(e: SubmitEvent) {
    e.preventDefault();
    if (this.isFormLocked) {
      return;
    }

    this.saveError = null;
    this.saveSuccessMessage = null;

    const currentForm: BrandingFormInput = {
      ...this.form,
      portalFeaturedCollections: this.featuredIdsText,
    };

    const errors = validateBrandingForm(currentForm);
    if (errors.length > 0) {
      this.saveError = this.formatErrorCode(errors[0]);
      return;
    }

    const payload = buildBrandingUpdate(currentForm);

    this.isSaving = true;
    try {
      const saved = await this.api.fetch<BrandingSettingsOut>("/sd/branding", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      this.applyBrandingData(saved);
      AppStateService.updateBranding(saved);
      const message = msg("Branding settings saved.");
      this.saveSuccessMessage = message;
      this.notify.toast({ message, variant: "success" });
    } catch (err) {
      const formatted = this.formatError(err);
      this.saveError = formatted;
      this.notify.toast({ message: formatted, variant: "danger" });
    } finally {
      this.isSaving = false;
    }
  }

  private async uploadAsset(kind: BrandingAssetKind, file: File) {
    const validationErrors = validateBrandingAssetFile(
      kind,
      file.size,
      file.name,
      file.type,
    );
    if (validationErrors.length > 0) {
      const formatted = this.formatErrorCode(validationErrors[0]);
      this.assetErrors = { ...this.assetErrors, [kind]: formatted };
      this.notify.toast({ message: formatted, variant: "danger" });
      return;
    }

    const auth = this.authState;
    if (!auth) {
      return;
    }

    this.setAssetBusy(kind, true);
    this.assetErrors = { ...this.assetErrors, [kind]: undefined };

    try {
      const formData = new FormData();
      formData.append("file", file);

      const resp = await fetch(`/api/sd/branding/${encodeURIComponent(kind)}`, {
        method: "POST",
        headers: {
          ...auth.headers,
        },
        body: formData,
      });

      if (!resp.ok) {
        if (resp.status === 401) {
          this.dispatchEvent(AuthService.createNeedLoginEvent());
        }
        let errorDetail: unknown;
        try {
          errorDetail = ((await resp.json()) as { detail?: unknown }).detail;
        } catch {
          // ignore non-JSON error body
        }
        throw new APIError({
          status: resp.status,
          message:
            typeof errorDetail === "string"
              ? errorDetail
              : msg("Asset upload failed."),
          errorCode: typeof errorDetail === "string" ? errorDetail : null,
        });
      }

      const body = (await resp.json()) as
        | BrandingSettingsOut
        | { branding?: BrandingSettingsOut; url?: string };

      if ("siteName" in body) {
        this.applyBrandingData(body);
      } else if (body.branding) {
        this.applyBrandingData(body.branding);
      } else {
        await this.fetchBranding({ silent: true });
      }
      if (this.branding) {
        AppStateService.updateBranding(this.branding);
      }

      this.assetVersions = { ...this.assetVersions, [kind]: Date.now() };
      this.notify.toast({
        message: msg(str`Uploaded ${this.assetLabel(kind)}.`),
        variant: "success",
      });
    } catch (err) {
      const formatted = this.formatError(err);
      this.assetErrors = { ...this.assetErrors, [kind]: formatted };
      this.notify.toast({ message: formatted, variant: "danger" });
    } finally {
      this.setAssetBusy(kind, false);
    }
  }

  private async deleteAsset(kind: BrandingAssetKind) {
    if (this.busyAssetKinds[kind]) {
      return;
    }

    this.setAssetBusy(kind, true);
    this.assetErrors = { ...this.assetErrors, [kind]: undefined };
    try {
      const res = await this.api.fetch<
        BrandingSettingsOut | { success?: boolean }
      >(`/sd/branding/${encodeURIComponent(kind)}`, {
        method: "DELETE",
      });

      if ("siteName" in res) {
        this.applyBrandingData(res);
      } else {
        await this.fetchBranding({ silent: true });
      }
      if (this.branding) {
        AppStateService.updateBranding(this.branding);
      }

      this.assetVersions = { ...this.assetVersions, [kind]: Date.now() };
      this.notify.toast({
        message: msg(str`Removed ${this.assetLabel(kind)}.`),
        variant: "success",
      });
    } catch (err) {
      const formatted = this.formatError(err);
      this.assetErrors = { ...this.assetErrors, [kind]: formatted };
      this.notify.toast({ message: formatted, variant: "danger" });
    } finally {
      this.setAssetBusy(kind, false);
    }
  }

  private assetLabel(kind: BrandingAssetKind): string {
    switch (kind) {
      case "favicon":
        return msg("Favicon");
      case "logo":
        return msg("Logo (Light Background)");
      case "logoDark":
        return msg("Logo (Dark Background)");
      case "displayFont":
        return msg("Display Font");
    }
  }

  private assetAccept(kind: BrandingAssetKind): string {
    return BRANDING_ASSET_LIMITS[kind].extensions
      .map((ext) => `.${ext}`)
      .join(",");
  }

  private assetDescription(kind: BrandingAssetKind): string {
    const spec = BRANDING_ASSET_LIMITS[kind];
    const exts = spec.extensions.map((e) => e.toUpperCase()).join(", ");
    const maxSize = formatStorageBytes(spec.maxBytes);
    return msg(str`Allowed: ${exts} (max ${maxSize})`);
  }

  private renderBrandingForm() {
    const selectedFeatured = parseFeaturedCollections(this.featuredIdsText);
    const titlePreview = formatBrandTitle(
      msg("Explore"),
      this.form.siteName,
      this.form.titleTemplate,
    );

    return html`
      <section
        aria-labelledby="sd-branding-general-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-5 border-b border-neutral-100 pb-3">
          <h2
            id="sd-branding-general-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Site Identity & Public Portal")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Configure site metadata, homepage mode, featured collections, and AGPL source attribution.",
            )}
          </p>
        </div>

        <form
          aria-labelledby="sd-branding-general-heading"
          class="space-y-5"
          @submit=${this.onSubmitBranding}
        >
          ${this.saveError
            ? html`<btrix-alert variant="danger">${this.saveError}</btrix-alert>`
            : nothing}
          ${this.saveSuccessMessage
            ? html`
                <btrix-alert variant="success" role="status">
                  ${this.saveSuccessMessage}
                </btrix-alert>
              `
            : nothing}

          <div class="grid gap-4 md:grid-cols-2">
            <sl-input
              name="siteName"
              label=${msg("Site Name")}
              required
              placeholder=${msg("e.g. Community Web Archive")}
              ?disabled=${this.isFormLocked}
              .value=${this.form.siteName}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  siteName: (e.target as HTMLInputElement).value,
                };
                this.saveError = null;
              }}
            ></sl-input>

            <div>
              <sl-input
                name="titleTemplate"
                label=${msg("Page Title Template")}
                required
                placeholder="{page} – {siteName}"
                help-text=${msg(
                  "Supports {page} and {siteName} placeholders.",
                )}
                ?disabled=${this.isFormLocked}
                .value=${this.form.titleTemplate}
                @sl-input=${(e: SlInputEvent) => {
                  this.form = {
                    ...this.form,
                    titleTemplate: (e.target as HTMLInputElement).value,
                  };
                  this.saveError = null;
                }}
              ></sl-input>
              ${titlePreview
                ? html`
                    <p class="mt-1 text-xs text-neutral-500">
                      ${msg("Preview")}:
                      <span class="font-medium text-neutral-700">
                        ${titlePreview}
                      </span>
                    </p>
                  `
                : nothing}
            </div>
          </div>

          <sl-textarea
            name="description"
            label=${msg("Site Description")}
            rows="2"
            help-text=${msg(
              "Short summary used for metadata and portal overview.",
            )}
            ?disabled=${this.isFormLocked}
            .value=${this.form.description}
            @sl-input=${(e: SlInputEvent) => {
              this.form = {
                ...this.form,
                description: (e.target as HTMLTextAreaElement).value,
              };
            }}
          ></sl-textarea>

          <sl-radio-group
            name="homepage"
            label=${msg("Homepage Mode")}
            help-text=${msg(
              "Choose whether visitors at / land on the public archive portal or the login page.",
            )}
            .value=${this.form.homepage}
            @sl-change=${(e: Event) => {
              const value = (e.target as SlRadioGroup).value as HomepageMode;
              this.form = { ...this.form, homepage: value };
            }}
          >
            <div class="mt-1 flex flex-wrap gap-4">
              <sl-radio value="portal" ?disabled=${this.isFormLocked}>
                ${msg("Public Portal")}
              </sl-radio>
              <sl-radio value="login" ?disabled=${this.isFormLocked}>
                ${msg("Login Page")}
              </sl-radio>
            </div>
          </sl-radio-group>

          <sl-textarea
            name="portalIntro"
            label=${msg("Portal Introduction")}
            rows="3"
            help-text=${msg(
              "Introductory text displayed at the top of the public portal.",
            )}
            ?disabled=${this.isFormLocked}
            .value=${this.form.portalIntro}
            @sl-input=${(e: SlInputEvent) => {
              this.form = {
                ...this.form,
                portalIntro: (e.target as HTMLTextAreaElement).value,
              };
            }}
          ></sl-textarea>

          <div class="space-y-3">
            ${this.publicCollections.length > 0
              ? html`
                  <sl-select
                    label=${msg("Featured Public Collections")}
                    multiple
                    clearable
                    hoist
                    help-text=${msg(
                      "Select public collections to highlight on the portal.",
                    )}
                    ?disabled=${this.isFormLocked}
                    .value=${selectedFeatured}
                    @sl-change=${(e: SlSelectEvent) => {
                      const val = (e.target as HTMLSelectElement & {
                        value: string[] | string;
                      }).value;
                      const list = Array.isArray(val)
                        ? val
                        : parseFeaturedCollections(val);
                      this.featuredIdsText = list.join(", ");
                    }}
                  >
                    ${this.publicCollections.map(
                      (coll) => html`
                        <sl-option value=${coll.id}>
                          ${coll.orgName ? `${coll.name} (${coll.orgName})` : coll.name}
                        </sl-option>
                      `,
                    )}
                  </sl-select>
                `
              : nothing}

            <sl-input
              name="portalFeaturedCollections"
              label=${msg("Featured Collection UUIDs")}
              placeholder="00000000-0000-0000-0000-000000000000, ..."
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              help-text=${msg(
                "Comma-separated collection UUIDs featured on the public portal.",
              )}
              ?disabled=${this.isFormLocked}
              .value=${this.featuredIdsText}
              @sl-input=${(e: SlInputEvent) => {
                this.featuredIdsText = (e.target as HTMLInputElement).value;
              }}
            ></sl-input>
          </div>

          <div class="grid gap-4 md:grid-cols-2">
            <sl-input
              name="footerText"
              label=${msg("Footer Text")}
              ?disabled=${this.isFormLocked}
              .value=${this.form.footerText}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  footerText: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-input
              name="sourceCodeUrl"
              type="url"
              label=${msg("Source Code URL (AGPL)")}
              placeholder="https://github.com/webrecorder/browsertrix"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              help-text=${msg(
                "Required for AGPL attribution. Leaving blank preserves the existing URL.",
              )}
              ?disabled=${this.isFormLocked}
              .value=${this.form.sourceCodeUrl}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  sourceCodeUrl: (e.target as HTMLInputElement).value,
                };
                this.saveError = null;
              }}
            ></sl-input>
          </div>

          <div class="flex justify-end border-t border-neutral-100 pt-4">
            <sl-button
              type="submit"
              variant="primary"
              size="small"
              ?loading=${this.isSaving}
              ?disabled=${this.isFormLocked}
            >
              ${msg("Save Branding")}
            </sl-button>
          </div>
        </form>
      </section>
    `;
  }

  private renderAssetCard(kind: BrandingAssetKind) {
    const busy = Boolean(this.busyAssetKinds[kind]);
    const error = this.assetErrors[kind];
    const baseUrl = resolveBrandingAssetUrl(this.branding, kind);
    const previewUrl = baseUrl
      ? appendCacheBuster(baseUrl, this.assetVersions[kind])
      : null;
    const inputId = `branding-asset-${kind}`;

    return html`
      <div class="flex flex-col justify-between rounded-md border border-neutral-200 p-4">
        <div class="space-y-3">
          <div class="flex items-start justify-between gap-2">
            <div>
              <h3 class="text-sm font-medium text-neutral-900">
                ${this.assetLabel(kind)}
              </h3>
              <p class="text-xs text-neutral-500">
                ${this.assetDescription(kind)}
              </p>
            </div>
            ${previewUrl
              ? html`
                  <btrix-badge variant="success" outline>
                    ${msg("Uploaded")}
                  </btrix-badge>
                `
              : html`
                  <btrix-badge variant="neutral" outline>
                    ${msg("Not set")}
                  </btrix-badge>
                `}
          </div>

          ${error
            ? html`<btrix-alert variant="danger">${error}</btrix-alert>`
            : nothing}

          ${kind === "displayFont"
            ? html`
                <div class="rounded border border-neutral-200 bg-neutral-50 p-3 text-xs text-neutral-700">
                  ${previewUrl
                    ? html`
                        <span class="font-mono break-all">${previewUrl}</span>
                      `
                    : html`
                        <span class="text-neutral-500">
                          ${msg("Using system default font.")}
                        </span>
                      `}
                </div>
              `
            : html`
                <div
                  class=${kind === "logoDark"
                    ? "flex h-24 items-center justify-center rounded border border-neutral-700 bg-neutral-900 p-3"
                    : "flex h-24 items-center justify-center rounded border border-neutral-200 bg-neutral-50 p-3"}
                >
                  ${previewUrl
                    ? html`
                        <img
                          src=${previewUrl}
                          alt=${this.assetLabel(kind)}
                          class="max-h-full max-w-full object-contain"
                        />
                      `
                    : html`
                        <span
                          class=${kind === "logoDark"
                            ? "text-xs text-neutral-400"
                            : "text-xs text-neutral-500"}
                        >
                          ${msg("No image uploaded")}
                        </span>
                      `}
                </div>
              `}
        </div>

        <div class="mt-4 flex flex-wrap items-center justify-between gap-2">
          <label
            for=${inputId}
            class="inline-flex cursor-pointer items-center gap-1.5 rounded border border-neutral-300 bg-white px-3 py-1.5 text-xs font-medium text-neutral-700 shadow-sm hover:bg-neutral-50"
          >
            <sl-icon name="upload" aria-hidden="true"></sl-icon>
            <span>${busy ? msg("Uploading…") : msg("Upload File")}</span>
            <input
              id=${inputId}
              type="file"
              accept=${this.assetAccept(kind)}
              class="sr-only"
              ?disabled=${busy || this.isLoading}
              @change=${(e: Event) => {
                const input = e.target as HTMLInputElement;
                const file = input.files?.[0];
                input.value = "";
                if (file) {
                  void this.uploadAsset(kind, file);
                }
              }}
            />
          </label>

          ${previewUrl
            ? html`
                <sl-button
                  type="button"
                  size="small"
                  variant="danger"
                  outline
                  ?loading=${busy}
                  ?disabled=${busy || this.isLoading}
                  @click=${() => void this.deleteAsset(kind)}
                >
                  ${msg("Remove")}
                </sl-button>
              `
            : nothing}
        </div>
      </div>
    `;
  }

  private renderAssetsSection() {
    return html`
      <section
        aria-labelledby="sd-branding-assets-heading"
        class="rounded-lg border border-neutral-200 bg-white p-6 shadow-sm"
      >
        <div class="mb-5 border-b border-neutral-100 pb-3">
          <h2
            id="sd-branding-assets-heading"
            class="text-base font-medium text-neutral-900"
          >
            ${msg("Logos, Favicon & Display Font")}
          </h2>
          <p class="text-xs text-neutral-500">
            ${msg(
              "Upload custom branding assets. Images are previewed safely as static image elements.",
            )}
          </p>
        </div>

        <div class="grid gap-4 md:grid-cols-2">
          ${ASSET_KINDS.map((kind) => this.renderAssetCard(kind))}
        </div>
      </section>
    `;
  }

  render() {
    if (!this.userInfo?.isSuperAdmin) {
      return;
    }

    return html`
      <btrix-document-title
        title=${msg("Branding – Admin")}
      ></btrix-document-title>

      <btrix-sd-admin-tabs active="branding"></btrix-sd-admin-tabs>

      <div class="border-b border-neutral-200 bg-white">
        <header
          class="mx-auto box-border flex w-full max-w-screen-desktop flex-wrap items-center justify-between gap-3 px-3 py-4 md:py-6"
        >
          <h1 class="text-xl font-semibold text-neutral-900">
            ${msg("Site Branding")}
          </h1>
          <sl-button
            type="button"
            size="small"
            ?loading=${this.isLoading}
            @click=${() => void this.fetchBranding()}
          >
            <sl-icon slot="prefix" name="arrow-clockwise"></sl-icon>
            ${msg("Refresh")}
          </sl-button>
        </header>
      </div>

      <main
        class="mx-auto box-border w-full max-w-screen-desktop space-y-6 px-3 py-6"
      >
        ${this.loadError
          ? html`<btrix-alert variant="danger">${this.loadError}</btrix-alert>`
          : nothing}
        ${this.renderBrandingForm()}
        ${this.renderAssetsSection()}
      </main>
    `;
  }
}
