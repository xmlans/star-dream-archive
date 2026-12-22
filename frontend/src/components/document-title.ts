import { type PropertyValues } from "lit";
import { customElement, property } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import {
  DEFAULT_SITE_NAME,
  formatBrandTitle,
} from "@/features/sd/branding-helpers";

/**
 * Updates user's browser title bar
 */
@customElement("btrix-document-title")
export class DocumentTitle extends BtrixElement {
  @property({ type: String })
  title = "";

  private get siteName() {
    return this.appState.branding?.siteName || DEFAULT_SITE_NAME;
  }

  disconnectedCallback(): void {
    // Reset back to default title
    document.title = this.siteName;

    super.disconnectedCallback();
  }

  protected updated(_changedProperties: PropertyValues<this>) {
    // Also runs when the branding settings arrive.
    if (this.title) {
      document.title = formatBrandTitle(
        this.title,
        this.siteName,
        this.appState.branding?.titleTemplate || "{page} - {siteName}",
      );
    }
  }
}
