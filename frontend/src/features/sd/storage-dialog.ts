import { localized, msg } from "@lit/localize";
import type { SlInputEvent, SlSelectEvent } from "@shoelace-style/shoelace";
import { html, nothing, type PropertyValues } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import {
  buildStorageCreate,
  buildStorageTest,
  buildStorageUpdate,
  formatStorageBytes,
  makeStorageEditForm,
  storageValidationErrors,
  type AccessAddressingStyle,
  type ProbeResult,
  type ProbeStep,
  type StorageBackendOut,
  type StorageEditForm,
  type StorageProvider,
  type StorageRole,
  type StorageStatus,
} from "@/features/sd/storage-form";
import { isApiError } from "@/utils/api";

function emptyStorageForm(): StorageEditForm {
  return {
    name: "",
    provider: "s3",
    endpointUrl: "",
    bucket: "",
    prefix: "",
    region: "",
    accessEndpointUrl: null,
    accessAddressingStyle: "virtual",
    role: "pool",
    status: "active",
    quotaBytes: 0,
    priority: 0,
    weight: 10,
    accessKey: "",
    secretKey: "",
  };
}

@customElement("btrix-sd-storage-dialog")
@localized()
export class SdStorageDialog extends BtrixElement {
  @property({ type: Boolean })
  open = false;

  @property({ type: Object })
  storage: StorageBackendOut | null = null;

  @state()
  private form: StorageEditForm = emptyStorageForm();

  @state()
  private errorMessage: string | null = null;

  @state()
  private probeResult: ProbeResult | null = null;

  @state()
  private isTesting = false;

  @state()
  private isSaving = false;

  private generation = 0;

  private get isEdit(): boolean {
    return this.storage !== null;
  }

  private get isLocked(): boolean {
    return Boolean(this.storage?.locked);
  }

  protected willUpdate(changedProperties: PropertyValues<this>) {
    if (changedProperties.has("open") || changedProperties.has("storage")) {
      this.generation++;
      this.resetFromProps();
    }
  }

  private resetFromProps() {
    this.form =
      this.open && this.storage
        ? makeStorageEditForm(this.storage)
        : emptyStorageForm();
    this.errorMessage = null;
    this.probeResult = null;
    this.isTesting = false;
    this.isSaving = false;
  }

  private formatError(code: string): string {
    switch (code) {
      case "storage_name_required":
        return msg("Bucket display name is required.");
      case "storage_endpoint_required":
        return msg("Endpoint URL is required.");
      case "storage_bucket_required":
        return msg("Bucket name is required.");
      case "storage_keys_required":
        return msg("Access key and secret key are required.");
      case "storage_whitespace_credentials":
        return msg("Credentials cannot consist only of whitespace.");
      case "storage_invalid_quota":
        return msg("Quota bytes must be a non-negative integer.");
      case "storage_invalid_priority":
        return msg("Priority must be an integer between -100 and 100.");
      case "storage_invalid_weight":
        return msg("Weight must be an integer between 1 and 100.");
      case "storage_locked_field":
        return msg(
          "Endpoint URL, bucket, and prefix cannot be changed while the bucket holds files or replicas.",
        );
      case "storage_pinned_by_org":
        return msg(
          "Cannot set readonly, disable, or change role while an organization is pinned to this bucket.",
        );
      case "storage_in_use":
        return msg("Storage bucket is currently in use.");
      case "storage_exists":
        return msg("A storage bucket with this ID already exists.");
      case "storage_id_invalid":
        return msg("Generated storage ID is invalid.");
      case "storage_test_failed":
        return msg(
          "Connection test failed. Check the step details below before saving.",
        );
      default:
        return code;
    }
  }

  private probeStepLabel(step: ProbeStep["step"]): string {
    switch (step) {
      case "address":
        return msg("Address");
      case "write":
        return msg("Write");
      case "read":
        return msg("Read");
      case "delete":
        return msg("Delete");
      case "list":
        return msg("List");
      default:
        return step;
    }
  }

  private handleError(err: unknown) {
    if (isApiError(err)) {
      if (
        err.errorCode &&
        typeof err.errorCode === "object" &&
        "result" in err.errorCode
      ) {
        const detail = err.errorCode as {
          code?: string;
          result?: ProbeResult;
        };
        if (detail.result) {
          this.probeResult = detail.result;
        }
        this.errorMessage = this.formatError(
          detail.code || "storage_test_failed",
        );
        return;
      }
      if (typeof err.errorCode === "string") {
        this.errorMessage = this.formatError(err.errorCode);
        return;
      }
      this.errorMessage = err.message;
      return;
    }
    if (err instanceof Error) {
      this.errorMessage = this.formatError(err.message);
      return;
    }
    this.errorMessage = msg("An unexpected error occurred.");
  }

  private async onTestConnection() {
    if (!this.open || this.isTesting || this.isSaving) return;
    const generation = this.generation;
    const tested = this.form;
    this.errorMessage = null;
    this.probeResult = null;
    let payload;
    try {
      payload = buildStorageTest(this.form, this.storage?.id);
    } catch (err) {
      this.handleError(err);
      return;
    }

    this.isTesting = true;
    try {
      const result = await this.api.fetch<ProbeResult>("/sd/storages/test", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (generation === this.generation && tested === this.form) {
        this.probeResult = result;
      }
    } catch (err) {
      if (generation === this.generation && tested === this.form) {
        this.handleError(err);
      }
    } finally {
      if (generation === this.generation) this.isTesting = false;
    }
  }

  private async onSubmit(e: SubmitEvent) {
    e.preventDefault();
    if (!this.open || this.isSaving || this.isTesting) return;
    this.errorMessage = null;

    const validationErrors = storageValidationErrors(this.form, {
      isCreate: !this.isEdit,
    });
    if (validationErrors.length > 0) {
      this.errorMessage = this.formatError(validationErrors[0]);
      return;
    }

    this.isSaving = true;
    try {
      if (this.isEdit && this.storage) {
        const update = buildStorageUpdate(
          this.storage,
          this.form,
          this.isLocked,
        );
        if (Object.keys(update).length === 0) {
          this.notify.toast({
            message: msg("No changes to save."),
            variant: "info",
          });
          this.close();
          return;
        }
        await this.api.fetch<StorageBackendOut>(
          `/sd/storages/${encodeURIComponent(this.storage.id)}`,
          {
            method: "PATCH",
            body: JSON.stringify(update),
          },
        );
        this.notify.toast({
          message: msg("Storage bucket updated."),
          variant: "success",
        });
      } else {
        const payload = buildStorageCreate(this.form);
        await this.api.fetch<StorageBackendOut>("/sd/storages", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        this.notify.toast({
          message: msg("Storage bucket created."),
          variant: "success",
        });
      }
      this.dispatchEvent(
        new CustomEvent("btrix-storage-saved", {
          bubbles: true,
          composed: true,
        }),
      );
      this.close();
    } catch (err) {
      this.handleError(err);
    } finally {
      this.isSaving = false;
    }
  }

  private close() {
    this.generation++;
    this.resetFromProps();
    this.dispatchEvent(
      new CustomEvent("btrix-dialog-close", {
        bubbles: true,
        composed: true,
      }),
    );
  }

  private renderProbeResult() {
    if (!this.probeResult) {
      return nothing;
    }
    const { ok, steps, error } = this.probeResult;
    return html`
      <div
        class="rounded-lg border p-3 text-sm ${
          ok
            ? "border-success-200 bg-success-50 text-success-900"
            : "border-danger-200 bg-danger-50 text-danger-900"
        }"
        role="status"
      >
        <div class="mb-2 flex items-center justify-between gap-2 font-medium">
          <span class="flex items-center gap-1.5">
            <sl-icon
              name=${ok ? "check-circle-fill" : "x-circle-fill"}
            ></sl-icon>
            ${
              ok ? msg("Connection test passed") : msg("Connection test failed")
            }
          </span>
          ${
            error
              ? html`<span class="font-mono text-xs">${error}</span>`
              : nothing
          }
        </div>
        ${
          steps.length > 0
            ? html`
              <ul class="space-y-1 text-xs">
                ${steps.map(
                  (step) => html`
                    <li class="flex items-center justify-between gap-2">
                      <span class="flex items-center gap-1.5">
                        <sl-icon
                          name=${step.ok ? "check-lg" : "x-lg"}
                          class=${
                            step.ok ? "text-success-700" : "text-danger-600"
                          }
                        ></sl-icon>
                        <span class="font-medium"
                          >${this.probeStepLabel(step.step)}</span
                        >
                        ${
                          step.error
                            ? html`<span class="font-mono text-danger-700"
                              >(${step.error})</span
                            >`
                            : nothing
                        }
                      </span>
                      <span class="font-mono text-neutral-600"
                        >${step.ms} ms</span
                      >
                    </li>
                  `,
                )}
              </ul>
            `
            : nothing
        }
      </div>
    `;
  }

  render() {
    const title = this.isEdit
      ? msg("Edit Storage Bucket")
      : msg("Add Storage Bucket");

    return html`
      <btrix-dialog
        class="[--width:44rem]"
        label=${title}
        ?open=${this.open}
        @sl-request-close=${(event: Event) => {
          if (this.isSaving) event.preventDefault();
        }}
        @sl-after-hide=${(event: Event) => {
          if (event.target === event.currentTarget && this.open) {
            this.close();
          }
        }}
      >
        <form
          id="sdStorageForm"
          class="grid gap-4"
          @submit=${this.onSubmit}
          @sl-input=${() => {
            this.probeResult = null;
          }}
          @sl-change=${() => {
            this.probeResult = null;
          }}
        >
          ${
            this.isLocked
              ? html`
                <btrix-alert variant="info">
                  ${msg(
                    "This bucket contains files or replicas. Endpoint URL, bucket, and prefix are locked.",
                  )}
                </btrix-alert>
              `
              : nothing
          }
          ${
            this.errorMessage
              ? html`
                <btrix-alert variant="danger">${this.errorMessage}</btrix-alert>
              `
              : nothing
          }

          <div class="grid gap-4 sm:grid-cols-2">
            <sl-input
              name="name"
              label=${msg("Display Name")}
              required
              maxlength="100"
              .value=${this.form.name}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  name: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-select
              name="provider"
              label=${msg("Provider")}
              hoist
              .value=${this.form.provider}
              @sl-change=${(e: SlSelectEvent) => {
                this.form = {
                  ...this.form,
                  provider: (e.target as HTMLSelectElement)
                    .value as StorageProvider,
                };
              }}
            >
              <sl-option value="s3">AWS S3</sl-option>
              <sl-option value="r2">Cloudflare R2</sl-option>
              <sl-option value="b2">Backblaze B2</sl-option>
              <sl-option value="minio">MinIO</sl-option>
              <sl-option value="other">${msg("Other")}</sl-option>
            </sl-select>
          </div>

          <div class="grid gap-4 sm:grid-cols-2">
            <sl-select
              name="role"
              label=${msg("Role")}
              hoist
              .value=${this.form.role}
              @sl-change=${(e: SlSelectEvent) => {
                this.form = {
                  ...this.form,
                  role: (e.target as HTMLSelectElement).value as StorageRole,
                };
              }}
            >
              <sl-option value="pool">${msg("Pool (Primary)")}</sl-option>
              <sl-option value="replica">${msg("Replica")}</sl-option>
            </sl-select>

            <sl-select
              name="status"
              label=${msg("Status")}
              hoist
              .value=${this.form.status}
              @sl-change=${(e: SlSelectEvent) => {
                this.form = {
                  ...this.form,
                  status: (e.target as HTMLSelectElement)
                    .value as StorageStatus,
                };
              }}
            >
              <sl-option value="active">${msg("Enabled")}</sl-option>
              <sl-option value="readonly">${msg("Read-only")}</sl-option>
              <sl-option value="disabled">${msg("Disabled")}</sl-option>
            </sl-select>
          </div>

          <sl-input
            name="endpointUrl"
            label=${msg("Endpoint URL")}
            placeholder="https://s3.us-east-1.amazonaws.com/"
            help-text=${msg(
              "Scheme and host only (without bucket or path), e.g. https://s3.example.com/",
            )}
            required
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            ?disabled=${this.isLocked}
            .value=${this.form.endpointUrl}
            @sl-input=${(e: SlInputEvent) => {
              this.form = {
                ...this.form,
                endpointUrl: (e.target as HTMLInputElement).value,
              };
            }}
          ></sl-input>

          <div class="grid gap-4 sm:grid-cols-3">
            <sl-input
              name="bucket"
              label=${msg("Bucket")}
              required
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              ?disabled=${this.isLocked}
              .value=${this.form.bucket}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  bucket: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-input
              name="prefix"
              label=${msg("Key Prefix")}
              placeholder="archive/"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              ?disabled=${this.isLocked}
              .value=${this.form.prefix}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  prefix: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-input
              name="region"
              label=${msg("Region")}
              placeholder="us-east-1"
              maxlength="64"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              .value=${this.form.region}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  region: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>
          </div>

          <div class="grid gap-4 sm:grid-cols-2">
            <sl-input
              name="accessEndpointUrl"
              label=${msg("Public Access Endpoint URL")}
              placeholder="https://cdn.example.com/"
              help-text=${msg(
                "Optional public URL or /path/ used in presigned replay links.",
              )}
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              .value=${this.form.accessEndpointUrl ?? ""}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  accessEndpointUrl: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-select
              name="accessAddressingStyle"
              label=${msg("Addressing Style")}
              hoist
              .value=${this.form.accessAddressingStyle}
              @sl-change=${(e: SlSelectEvent) => {
                this.form = {
                  ...this.form,
                  accessAddressingStyle: (e.target as HTMLSelectElement)
                    .value as AccessAddressingStyle,
                };
              }}
            >
              <sl-option value="virtual">${msg("Virtual-hosted")}</sl-option>
              <sl-option value="path">${msg("Path-style")}</sl-option>
            </sl-select>
          </div>

          <div class="grid gap-4 sm:grid-cols-2">
            <sl-input
              name="accessKey"
              type="password"
              password-toggle
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              label=${msg("Access Key")}
              placeholder=${this.storage?.accessKeyMasked || ""}
              help-text=${
                this.isEdit ? msg("Leave blank to keep the existing key.") : ""
              }
              ?required=${!this.isEdit}
              .value=${this.form.accessKey}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  accessKey: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>

            <sl-input
              name="secretKey"
              type="password"
              password-toggle
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              label=${msg("Secret Key")}
              placeholder=${this.storage?.secretKeyMasked || ""}
              help-text=${
                this.isEdit ? msg("Leave blank to keep the existing key.") : ""
              }
              ?required=${!this.isEdit}
              .value=${this.form.secretKey}
              @sl-input=${(e: SlInputEvent) => {
                this.form = {
                  ...this.form,
                  secretKey: (e.target as HTMLInputElement).value,
                };
              }}
            ></sl-input>
          </div>

          <div class="grid gap-4 sm:grid-cols-3">
            <sl-input
              name="quotaBytes"
              type="number"
              min="0"
              max=${Number.MAX_SAFE_INTEGER}
              step="1"
              label=${msg("Quota (Bytes)")}
              help-text=${
                this.form.quotaBytes > 0
                  ? formatStorageBytes(this.form.quotaBytes)
                  : msg("0 = Unlimited")
              }
              .value=${String(this.form.quotaBytes)}
              @sl-input=${(e: SlInputEvent) => {
                const raw = (e.target as HTMLInputElement).value;
                this.form = {
                  ...this.form,
                  quotaBytes: raw === "" ? 0 : Number(raw),
                };
              }}
            ></sl-input>

            <sl-input
              name="priority"
              type="number"
              min="-100"
              max="100"
              step="1"
              label=${msg("Priority (-100 to 100)")}
              .value=${String(this.form.priority)}
              @sl-input=${(e: SlInputEvent) => {
                const raw = (e.target as HTMLInputElement).value;
                this.form = {
                  ...this.form,
                  priority: raw === "" ? 0 : Number(raw),
                };
              }}
            ></sl-input>

            <sl-input
              name="weight"
              type="number"
              min="1"
              max="100"
              step="1"
              label=${msg("Weight (1 to 100)")}
              .value=${String(this.form.weight)}
              @sl-input=${(e: SlInputEvent) => {
                const raw = (e.target as HTMLInputElement).value;
                this.form = {
                  ...this.form,
                  weight: raw === "" ? 10 : Number(raw),
                };
              }}
            ></sl-input>
          </div>

          ${this.renderProbeResult()}
        </form>

        <div
          slot="footer"
          class="flex flex-wrap items-center justify-between gap-2"
        >
          <sl-button
            type="button"
            size="small"
            ?loading=${this.isTesting}
            ?disabled=${this.isSaving || this.isTesting}
            @click=${this.onTestConnection}
          >
            <sl-icon slot="prefix" name="plug"></sl-icon>
            ${msg("Test Connection")}
          </sl-button>

          <div class="flex items-center gap-2">
            <sl-button
              type="button"
              size="small"
              ?disabled=${this.isSaving}
              @click=${this.close}
            >
              ${msg("Cancel")}
            </sl-button>
            <sl-button
              variant="primary"
              type="button"
              @click=${() =>
                this.renderRoot
                  .querySelector<HTMLFormElement>("#sdStorageForm")
                  ?.requestSubmit()}
              size="small"
              ?loading=${this.isSaving}
              ?disabled=${this.isSaving || this.isTesting}
            >
              ${this.isEdit ? msg("Save Changes") : msg("Create Bucket")}
            </sl-button>
          </div>
        </div>
      </btrix-dialog>
    `;
  }
}
