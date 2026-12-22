import { localized, msg, str } from "@lit/localize";
import type { SlInputEvent } from "@shoelace-style/shoelace";
import { html, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import {
  EXTERNAL_LINK_CODE_MAX_LENGTH,
  EXTERNAL_LINK_LABEL_MAX_LENGTH,
  EXTERNAL_LINK_NOTE_MAX_LENGTH,
  EXTERNAL_LINK_URL_MAX_LENGTH,
  MAX_EXTERNAL_LINKS,
  normalizeExternalLinks,
  validateExternalLink,
  validateExternalLinks,
  type ExternalLink,
} from "@/features/sd/branding-helpers";

export {
  MAX_EXTERNAL_LINKS,
  normalizeExternalLinks,
  validateExternalLink,
  validateExternalLinks,
  type ExternalLink,
};

export interface ExternalLinksChangeDetail {
  links: ExternalLink[];
}

export type ExternalLinksChangeEvent = CustomEvent<ExternalLinksChangeDetail>;

@customElement("btrix-sd-external-links-editor")
@localized()
export class SdExternalLinksEditor extends BtrixElement {
  @property({ type: Array })
  links: ExternalLink[] = [];

  @property({ type: Boolean })
  disabled = false;

  @state()
  private editingIndex: number | null = null;

  @state()
  private draftLabel = "";

  @state()
  private draftUrl = "";

  @state()
  private draftCode = "";

  @state()
  private draftNote = "";

  @state()
  private draftError: string | null = null;

  private resetDraft() {
    this.editingIndex = null;
    this.draftLabel = "";
    this.draftUrl = "";
    this.draftCode = "";
    this.draftNote = "";
    this.draftError = null;
  }

  private startEdit(index: number) {
    const item = this.links.at(index);
    if (!item) {
      return;
    }
    this.editingIndex = index;
    this.draftLabel = item.label;
    this.draftUrl = item.url;
    this.draftCode = item.code ?? "";
    this.draftNote = item.note ?? "";
    this.draftError = null;
  }

  private emitChange(nextLinks: ExternalLink[]) {
    this.links = nextLinks;
    this.dispatchEvent(
      new CustomEvent<ExternalLinksChangeDetail>("btrix-external-links-change", {
        detail: { links: nextLinks },
        bubbles: true,
        composed: true,
      }),
    );
  }

  private formatErrorCode(code: string): string {
    switch (code) {
      case "external_links_too_many":
        return msg(
          str`You can add at most ${MAX_EXTERNAL_LINKS} external links.`,
        );
      case "external_link_label_required":
        return msg("Link label is required.");
      case "external_link_label_too_long":
        return msg(
          str`Link label must be ${EXTERNAL_LINK_LABEL_MAX_LENGTH} characters or fewer.`,
        );
      case "external_link_invalid_url":
        return msg("Link URL must be a valid http:// or https:// URL.");
      case "external_link_url_too_long":
        return msg(
          str`Link URL must be ${EXTERNAL_LINK_URL_MAX_LENGTH} characters or fewer.`,
        );
      case "external_link_code_too_long":
        return msg(
          str`Extraction code must be ${EXTERNAL_LINK_CODE_MAX_LENGTH} characters or fewer.`,
        );
      case "external_link_note_too_long":
        return msg(
          str`Note must be ${EXTERNAL_LINK_NOTE_MAX_LENGTH} characters or fewer.`,
        );
      default:
        return code || msg("Invalid external link.");
    }
  }

  private saveDraft() {
    if (this.disabled) {
      return;
    }

    const candidate: ExternalLink = {
      label: this.draftLabel,
      url: this.draftUrl,
      code: this.draftCode || undefined,
      note: this.draftNote || undefined,
    };

    const linkErrors = validateExternalLink(candidate);
    if (linkErrors.length > 0) {
      this.draftError = this.formatErrorCode(linkErrors[0]);
      return;
    }

    const current = Array.isArray(this.links) ? [...this.links] : [];
    if (
      this.editingIndex === null &&
      current.length >= MAX_EXTERNAL_LINKS
    ) {
      this.draftError = this.formatErrorCode("external_links_too_many");
      return;
    }

    if (
      this.editingIndex !== null &&
      this.editingIndex >= 0 &&
      this.editingIndex < current.length
    ) {
      current[this.editingIndex] = {
        ...candidate,
        id: current[this.editingIndex].id,
      };
    } else {
      current.push(candidate);
    }

    const listErrors = validateExternalLinks(current);
    if (listErrors.length > 0) {
      this.draftError = this.formatErrorCode(listErrors[0]);
      return;
    }

    const normalized = normalizeExternalLinks(current);
    this.resetDraft();
    this.emitChange(normalized);
  }

  private removeLink(index: number) {
    if (this.disabled) {
      return;
    }
    const next = this.links.filter((_, idx) => idx !== index);
    if (this.editingIndex === index) {
      this.resetDraft();
    } else if (this.editingIndex !== null && this.editingIndex > index) {
      this.editingIndex -= 1;
    }
    this.emitChange(next);
  }

  private moveLink(index: number, delta: -1 | 1) {
    if (this.disabled) {
      return;
    }
    const targetIndex = index + delta;
    if (targetIndex < 0 || targetIndex >= this.links.length) {
      return;
    }
    const next = [...this.links];
    const [moved] = next.splice(index, 1);
    next.splice(targetIndex, 0, moved);

    if (this.editingIndex === index) {
      this.editingIndex = targetIndex;
    } else if (this.editingIndex === targetIndex) {
      this.editingIndex = index;
    }

    this.emitChange(next);
  }

  private onDraftKeydown(e: KeyboardEvent) {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      this.saveDraft();
    }
  }

  render() {
    const items = Array.isArray(this.links) ? this.links : [];
    const atLimit = items.length >= MAX_EXTERNAL_LINKS;
    const isEditing = this.editingIndex !== null;

    return html`
      <div class="space-y-4">
        ${items.length > 0
          ? html`
              <ul class="divide-y divide-neutral-200 rounded-md border border-neutral-200 bg-white">
                ${items.map((link, index) => {
                  const activeEdit = this.editingIndex === index;
                  return html`
                    <li
                      class=${activeEdit
                        ? "bg-primary-50/40 p-3"
                        : "p-3 hover:bg-neutral-50"}
                    >
                      <div
                        class="flex flex-wrap items-start justify-between gap-2"
                      >
                        <div class="min-w-0 flex-1 space-y-1">
                          <div class="flex flex-wrap items-center gap-2">
                            <span class="font-medium text-neutral-900">
                              ${link.label}
                            </span>
                            ${link.code
                              ? html`
                                  <btrix-badge variant="neutral" outline>
                                    ${msg("Code")}: ${link.code}
                                  </btrix-badge>
                                `
                              : nothing}
                          </div>
                          <div class="truncate text-xs text-primary-700">
                            <a
                              href=${link.url}
                              target="_blank"
                              rel="noopener noreferrer nofollow"
                              class="hover:underline"
                            >
                              ${link.url}
                            </a>
                          </div>
                          ${link.note
                            ? html`
                                <p class="text-xs text-neutral-600">
                                  ${link.note}
                                </p>
                              `
                            : nothing}
                        </div>

                        <div class="flex shrink-0 items-center gap-1">
                          <sl-button
                            type="button"
                            size="small"
                            aria-label=${msg(str`Move ${link.label} up`)}
                            ?disabled=${this.disabled || index === 0}
                            @click=${() => this.moveLink(index, -1)}
                          >
                            <sl-icon name="arrow-up"></sl-icon>
                          </sl-button>
                          <sl-button
                            type="button"
                            size="small"
                            aria-label=${msg(str`Move ${link.label} down`)}
                            ?disabled=${this.disabled ||
                            index === items.length - 1}
                            @click=${() => this.moveLink(index, 1)}
                          >
                            <sl-icon name="arrow-down"></sl-icon>
                          </sl-button>
                          <sl-button
                            type="button"
                            size="small"
                            aria-label=${msg(str`Edit ${link.label}`)}
                            ?disabled=${this.disabled}
                            @click=${() => this.startEdit(index)}
                          >
                            ${msg("Edit")}
                          </sl-button>
                          <sl-button
                            type="button"
                            size="small"
                            variant="danger"
                            outline
                            aria-label=${msg(str`Remove ${link.label}`)}
                            ?disabled=${this.disabled}
                            @click=${() => this.removeLink(index)}
                          >
                            <sl-icon name="trash"></sl-icon>
                          </sl-button>
                        </div>
                      </div>
                    </li>
                  `;
                })}
              </ul>
            `
          : html`
              <p class="rounded-md border border-dashed border-neutral-300 p-4 text-center text-xs text-neutral-500">
                ${msg("No external links added yet.")}
              </p>
            `}

        <div class="rounded-md border border-neutral-200 bg-neutral-50 p-4">
          <div class="mb-3 flex items-center justify-between gap-2">
            <h3 class="text-sm font-medium text-neutral-900">
              ${isEditing
                ? msg("Edit External Link")
                : msg("Add External Link")}
            </h3>
            <span class="text-xs text-neutral-500">
              ${msg(
                str`${items.length} / ${MAX_EXTERNAL_LINKS} links`,
              )}
            </span>
          </div>

          ${this.draftError
            ? html`
                <div class="mb-3">
                  <btrix-alert variant="danger">${this.draftError}</btrix-alert>
                </div>
              `
            : nothing}

          <div class="grid gap-3 sm:grid-cols-2">
            <sl-input
              label=${msg("Label")}
              size="small"
              maxlength=${String(EXTERNAL_LINK_LABEL_MAX_LENGTH)}
              placeholder=${msg("e.g. Baidu Netdisk Mirror")}
              ?disabled=${this.disabled || (atLimit && !isEditing)}
              .value=${this.draftLabel}
              @sl-input=${(e: SlInputEvent) => {
                this.draftLabel = (e.target as HTMLInputElement).value;
                this.draftError = null;
              }}
              @keydown=${this.onDraftKeydown}
            ></sl-input>

            <sl-input
              label=${msg("URL")}
              size="small"
              type="url"
              maxlength=${String(EXTERNAL_LINK_URL_MAX_LENGTH)}
              placeholder="https://pan.example.com/s/..."
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              ?disabled=${this.disabled || (atLimit && !isEditing)}
              .value=${this.draftUrl}
              @sl-input=${(e: SlInputEvent) => {
                this.draftUrl = (e.target as HTMLInputElement).value;
                this.draftError = null;
              }}
              @keydown=${this.onDraftKeydown}
            ></sl-input>

            <sl-input
              label=${msg("Extraction Code (Optional)")}
              size="small"
              maxlength=${String(EXTERNAL_LINK_CODE_MAX_LENGTH)}
              placeholder=${msg("e.g. abcd")}
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              ?disabled=${this.disabled || (atLimit && !isEditing)}
              .value=${this.draftCode}
              @sl-input=${(e: SlInputEvent) => {
                this.draftCode = (e.target as HTMLInputElement).value;
                this.draftError = null;
              }}
              @keydown=${this.onDraftKeydown}
            ></sl-input>

            <sl-input
              label=${msg("Note (Optional)")}
              size="small"
              maxlength=${String(EXTERNAL_LINK_NOTE_MAX_LENGTH)}
              placeholder=${msg("e.g. Includes WARC + PDF exports")}
              ?disabled=${this.disabled || (atLimit && !isEditing)}
              .value=${this.draftNote}
              @sl-input=${(e: SlInputEvent) => {
                this.draftNote = (e.target as HTMLInputElement).value;
                this.draftError = null;
              }}
              @keydown=${this.onDraftKeydown}
            ></sl-input>
          </div>

          <div class="mt-3 flex flex-wrap items-center justify-end gap-2">
            ${isEditing
              ? html`
                  <sl-button
                    type="button"
                    size="small"
                    ?disabled=${this.disabled}
                    @click=${this.resetDraft}
                  >
                    ${msg("Cancel")}
                  </sl-button>
                `
              : nothing}
            <sl-button
              type="button"
              variant="primary"
              size="small"
              ?disabled=${this.disabled || (atLimit && !isEditing)}
              @click=${this.saveDraft}
            >
              <sl-icon
                slot="prefix"
                name=${isEditing ? "check-lg" : "plus-lg"}
              ></sl-icon>
              ${isEditing ? msg("Update Link") : msg("Add Link")}
            </sl-button>
          </div>
        </div>
      </div>
    `;
  }
}
