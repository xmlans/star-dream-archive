import { localized, msg } from "@lit/localize";
import { css, html, LitElement, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";
import type { RwpUrlChangeEvent } from "replaywebpage";

@customElement("btrix-sd-site-download")
@localized()
export class SiteDownload extends LitElement {
  @property() org = "";
  @property() collection = "";
  @property({ type: Boolean }) allowed = false;
  @state() private host = "";
  private replayCollection = "";

  static styles = css`
    :host { display:block; max-width:100%; margin-left:auto }
    a { display:inline-flex; align-items:center; gap:7px; padding:8px 16px;
        font:500 14px/1.4 system-ui,sans-serif; background:#dcebff; color:#123c7a;
        border:0; border-radius:99px; text-decoration:none }
    a:hover { background:#bcd8ff }
    a:focus-visible { outline:3px solid #1a4f9c; outline-offset:2px }
    svg { flex:none }
  `;

  onReplay(detail: RwpUrlChangeEvent["detail"]) {
    // RWP can still report view="pages" while replaying a selected page.
    let host = "";
    if (detail.url && !detail.replayNotFoundError) {
      try {
        const url = new URL(detail.url);
        if (["https:", "http:"].includes(url.protocol) && !url.username && !url.password) {
          host = url.hostname;
        }
      } catch {
        // The player can send an intermediate or incomplete location.
      }
    }
    this.replayCollection = this.org + "/" + this.collection;
    this.host = host;
    this.requestUpdate();
  }

  render() {
    if (!this.allowed || !this.org || !this.collection || !this.host ||
      this.replayCollection !== this.org + "/" + this.collection) return nothing;
    const base = `/api/public/orgs/${encodeURIComponent(this.org)}/collections/${encodeURIComponent(this.collection)}`;
    const href = `${base}/download-site?${new URLSearchParams({ host: this.host }).toString()}`;
    const label = msg("Download site as WACZ");
    // Let the browser stream the attachment to disk, including large exports.
    return html`<a href=${href} download aria-label=${label + " · " + this.host}
      title=${this.host + " · " + msg("Only this host is included. Resources from other hosts are excluded.")}>
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M12 3v12m-5-5 5 5 5-5M3 16v5h18v-5" />
      </svg>${label}
    </a>`;
  }
}
