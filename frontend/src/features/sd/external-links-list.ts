import { localized, msg, str } from "@lit/localize";
import { html, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import {
  isValidHttpUrl,
  type ExternalLink,
} from "@/features/sd/branding-helpers";

@customElement("btrix-sd-external-links-list")
@localized()
export class SdExternalLinksList extends BtrixElement {
  @property({ type: Array })
  links: ExternalLink[] = [];

  @state()
  private copiedIndex: number | null = null;

  @state()
  private copyStatusText = "";

  private copyTimer: number | null = null;
  private lastAnnouncement = "";

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this.copyTimer !== null) {
      window.clearTimeout(this.copyTimer);
      this.copyTimer = null;
    }
  }

  private async copyCode(code: string, index: number) {
    if (this.copyTimer !== null) {
      window.clearTimeout(this.copyTimer);
      this.copyTimer = null;
    }

    let ok = false;
    try {
      await navigator.clipboard.writeText(code);
      ok = true;
    } catch {
      ok = false;
    }

    this.copiedIndex = ok ? index : null;

    let announcement = ok ? msg("Copied") : msg("Copy failed");
    if (announcement === this.lastAnnouncement) {
      announcement += "\u00A0";
    }
    this.lastAnnouncement = announcement;
    this.copyStatusText = announcement;

    this.copyTimer = window.setTimeout(() => {
      this.copiedIndex = null;
      this.copyStatusText = "";
      this.copyTimer = null;
    }, 2000);
  }

  render() {
    const safeLinks = Array.isArray(this.links)
      ? this.links.filter(
          (link) =>
            typeof link.label === "string" &&
            link.label.trim().length > 0 &&
            typeof link.url === "string" &&
            isValidHttpUrl(link.url),
        )
      : [];

    if (safeLinks.length === 0) {
      return nothing;
    }

    return html`
      <div class="space-y-2">
        <ul class="divide-y divide-neutral-200 rounded-md border border-neutral-200 bg-white">
          ${safeLinks.map((link, index) => {
            const label = link.label.trim();
            const url = link.url.trim();
            const code = typeof link.code === "string" ? link.code.trim() : "";
            const note = typeof link.note === "string" ? link.note.trim() : "";
            const isCopied = this.copiedIndex === index;

            return html`
              <li class="px-3 py-2.5">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <a
                    href=${url}
                    target="_blank"
                    rel="noopener noreferrer nofollow"
                    class="inline-flex items-center gap-1.5 text-sm font-medium text-primary-700 hover:underline"
                  >
                    <span>${label}</span>
                    <sl-icon
                      name="box-arrow-up-right"
                      class="text-xs"
                      aria-hidden="true"
                    ></sl-icon>
                  </a>

                  ${code
                    ? html`
                        <div class="inline-flex items-center gap-1.5">
                          <btrix-badge variant="neutral" outline>
                            <span class="font-mono">
                              ${msg("Extraction Code")}: ${code}
                            </span>
                          </btrix-badge>
                          <sl-button
                            type="button"
                            size="small"
                            aria-label=${msg(
                              str`Copy extraction code for ${label}`,
                            )}
                            @click=${() => void this.copyCode(code, index)}
                          >
                            <sl-icon
                              slot="prefix"
                              name=${isCopied ? "check-lg" : "copy"}
                              aria-hidden="true"
                            ></sl-icon>
                            ${isCopied ? msg("Copied") : msg("Copy")}
                          </sl-button>
                        </div>
                      `
                    : nothing}
                </div>

                ${note
                  ? html`<p class="mt-1 text-xs text-neutral-600">${note}</p>`
                  : nothing}
              </li>
            `;
          })}
        </ul>
        <span role="status" class="sr-only">${this.copyStatusText}</span>
      </div>
    `;
  }
}
