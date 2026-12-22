import { localized, msg, str } from "@lit/localize";
import type { Book, NavItem, Rendition } from "epubjs";
import { css, html, nothing } from "lit";
import { customElement, property, query, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import {
  clampTextSize,
  loadProgress,
  loadReaderSettings,
  MAX_TEXT_SIZE,
  MIN_TEXT_SIZE,
  READER_THEMES,
  saveProgress,
  saveReaderSettings,
  type ReaderTheme,
} from "@/features/sd/media-progress";
import { symbolIcon } from "@/features/sd/portal-design";
import {
  buildLibraryHref,
  type MediaDetails,
} from "@/features/sd/portal-helpers";

const PAPER: Record<ReaderTheme, { page: string; text: string; link: string }> =
  {
    light: { page: "#ffffff", text: "#1a1633", link: "#1a4f9c" },
    sepia: { page: "#fbf3e2", text: "#43341f", link: "#7a4a12" },
    dark: { page: "#1c1a26", text: "#dedae9", link: "#a9c8ff" },
  };

/**
 * A book is a stranger's web page. epub.js shows it in a frame that can't run
 * scripts, and this rule keeps it from loading anything from other sites.
 */
const BOOK_POLICY =
  "default-src 'none'; img-src blob: data:; media-src blob: data:; " +
  "font-src blob: data:; style-src blob: data: 'unsafe-inline'";

/** Reads an EPUB in the browser. */
@customElement("btrix-sd-reader")
@localized()
export class SdReader extends BtrixElement {
  static styles = css`
    :host {
      --page: #fff;
      --text: #1a1633;
      --edge: color-mix(in srgb, var(--text) 18%, transparent);
      --soft: color-mix(in srgb, var(--text) 8%, transparent);
      position: fixed;
      inset: 0;
      z-index: 50;
      display: grid;
      grid-template-rows: auto minmax(0, 1fr) auto;
      background: var(--page);
      color: var(--text);
      font-size: 16px;
      line-height: 1.5;
    }
    :host([theme="sepia"]) {
      --page: #fbf3e2;
      --text: #43341f;
    }
    :host([theme="dark"]) {
      --page: #1c1a26;
      --text: #dedae9;
    }
    * {
      box-sizing: border-box;
    }
    btrix-document-title {
      display: none;
    }
    /* The shared base sheet comes later and resets bare elements, hence :host */
    header,
    footer {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 8px max(12px, env(safe-area-inset-left));
      border: 0 solid var(--edge);
    }
    header {
      position: relative;
      border-bottom-width: 1px;
    }
    footer {
      justify-content: space-between;
      padding-bottom: max(8px, env(safe-area-inset-bottom));
      border-top-width: 1px;
      font-size: 14px;
      font-variant-numeric: tabular-nums;
    }
    :host h1 {
      flex: 1;
      min-width: 0;
      margin: 0;
      overflow: hidden;
      font-size: 16px;
      font-weight: 650;
      text-align: center;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    :host button,
    :host .button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-width: 44px;
      min-height: 44px;
      padding: 0 14px;
      border: 0;
      border-radius: 99px;
      background: transparent;
      color: inherit;
      font: inherit;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
    }
    :host button:hover:not(:disabled),
    :host .button:hover,
    :host button[aria-expanded="true"],
    :host button[aria-pressed="true"] {
      background: var(--soft);
    }
    :host button:disabled {
      opacity: 0.35;
      cursor: default;
    }
    :focus-visible {
      outline: 3px solid currentColor;
      outline-offset: -3px;
    }
    svg {
      flex: none;
      width: 20px;
      height: 20px;
    }
    main {
      position: relative;
      min-height: 0;
      width: 100%;
      max-width: 1180px;
      margin-inline: auto;
      padding: 16px 0;
      overflow: hidden;
    }
    #book {
      width: 100%;
      height: 100%;
    }
    .notice {
      position: absolute;
      inset: 0;
      display: grid;
      place-content: center;
      justify-items: center;
      gap: 16px;
      padding: 24px;
      text-align: center;
    }
    .panel {
      position: absolute;
      top: calc(100% + 8px);
      right: 12px;
      z-index: 2;
      width: min(360px, 100vw - 24px);
      max-height: min(70vh, 640px);
      overflow: auto;
      overscroll-behavior: contain;
      padding: 12px;
      border: 1px solid var(--edge);
      border-radius: 24px;
      background: var(--page);
      box-shadow: 0 12px 40px rgb(20 16 40 / 0.22);
    }
    :host .panel h2 {
      margin: 4px 10px 8px;
      font-size: 15px;
      font-weight: 650;
    }
    .panel ul {
      margin: 0;
      padding: 0;
      list-style: none;
    }
    :host .panel li button {
      justify-content: flex-start;
      width: 100%;
      padding-block: 6px;
      border-radius: 16px;
      font-weight: 500;
      text-align: left;
      overflow-wrap: anywhere;
    }
    .panel ul ul {
      padding-left: 18px;
    }
    .row {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-bottom: 10px;
    }
    .row > * {
      flex: 1;
    }
    .row span {
      text-align: center;
    }
    :host .swatch {
      border: 1px solid var(--edge);
      background: var(--swatch) !important;
      color: var(--swatch-text);
    }
    :host .swatch[aria-pressed="true"] {
      box-shadow: inset 0 0 0 2px currentColor;
    }
    @media (max-width: 560px) {
      .wide {
        position: absolute;
        width: 1px;
        height: 1px;
        overflow: hidden;
        clip-path: inset(50%);
      }
      :host header button,
      :host header .button {
        padding: 0 10px;
      }
      main {
        padding: 8px 0;
      }
    }
  `;

  @property({ type: String }) mediaId = "";
  @property({ type: String, reflect: true }) theme: ReaderTheme = "light";

  @state() private details?: MediaDetails;
  @state() private stage: "loading" | "ready" | "missing" | "broken" =
    "loading";
  @state() private loaded = 0;
  @state() private size = 100;
  @state() private chapters: NavItem[] = [];
  @state() private panel: "" | "contents" | "settings" = "";
  @state() private percent = 0;
  @state() private atStart = true;
  @state() private atEnd = false;

  @query("#book") private readonly container?: HTMLElement | null;

  private book?: Book;
  private rendition?: Rendition;
  private pending?: AbortController;
  private touch?: { x: number; y: number };

  connectedCallback() {
    super.connectedCallback();
    const settings = loadReaderSettings();
    this.size = settings.size;
    this.theme = settings.theme;
    // The page behind must not scroll
    const { style } = document.documentElement;
    style.overflow = "hidden";
    style.scrollbarGutter = "auto";
    window.addEventListener("keydown", this.onKey);
    void this.updateComplete.then(async () => this.open());
  }

  disconnectedCallback() {
    this.pending?.abort();
    this.book?.destroy();
    this.pending = this.book = this.rendition = undefined;
    const { style } = document.documentElement;
    style.overflow = style.scrollbarGutter = "";
    window.removeEventListener("keydown", this.onKey);
    super.disconnectedCallback();
  }

  private get source() {
    return `/api/sd/public/media/${encodeURIComponent(this.mediaId)}`;
  }

  private async open() {
    this.pending?.abort();
    const request = new AbortController();
    this.pending = request;
    this.stage = "loading";
    this.loaded = 0;
    try {
      const [response, { default: ePub }] = await Promise.all([
        fetch(this.source, { signal: request.signal }),
        import(/* webpackChunkName: "epub" */ "epubjs"),
      ]);
      const details = response.ok
        ? ((await response.json()) as MediaDetails)
        : undefined;
      if (this.pending !== request) return;
      if (response.status === 404 || (details && details.format !== "epub")) {
        this.stage = "missing";
        return;
      }
      if (!details) throw new Error(`status ${response.status}`);
      this.details = details;
      const data = await this.download(details.size, request.signal);
      if (this.pending !== request) return;
      await this.show(ePub(data));
    } catch (err) {
      if (this.pending !== request) return;
      console.debug(err);
      this.stage = "broken";
    }
  }

  private async download(size: number, signal: AbortSignal) {
    const response = await fetch(`${this.source}/content`, { signal });
    if (!response.ok || !response.body) {
      throw new Error(`status ${response.status}`);
    }
    const data = new Uint8Array(size);
    const reader = response.body.getReader();
    for (let at = 0; ; ) {
      const { done, value } = await reader.read();
      if (done) {
        if (at !== size) throw new Error("incomplete");
        return data.buffer;
      }
      data.set(value, at);
      at += value.length;
      this.loaded = Math.floor((at / size) * 100);
    }
  }

  private async show(book: Book) {
    this.book?.destroy();
    this.book = book;
    await new Promise<void>((resolve, reject) => {
      // `ready` stays pending for a damaged file
      (book as unknown as { on: Rendition["on"] }).on("openFailed", reject);
      void book.ready.then(() => resolve(), reject);
    });
    if (this.book !== book) return;
    book.spine.hooks.content.register((page: Document) => {
      const rule = page.createElement("meta");
      rule.setAttribute("http-equiv", "Content-Security-Policy");
      rule.setAttribute("content", BOOK_POLICY);
      page.querySelector("head")?.prepend(rule);
    });
    const rendition = book.renderTo(this.container!, {
      width: "100%",
      height: "100%",
      flow: "paginated",
      minSpreadWidth: 900,
      allowScriptedContent: false,
    });
    this.rendition = rendition;
    for (const name of READER_THEMES) {
      const { page, text, link } = PAPER[name];
      rendition.themes.register(name, {
        body: {
          background: `${page} !important`,
          color: `${text} !important`,
        },
        // Books often set black text, which disappears on a dark page
        "body *": name === "light" ? {} : { color: "inherit !important" },
        "a, a *": { color: `${link} !important` },
        "img, svg, video": { "max-width": "100% !important" },
      });
    }
    this.applySettings();
    rendition.hooks.content.register((contents: { document: Document }) => {
      contents.document.addEventListener("click", (e) => {
        const link = (e.target as Element).closest<HTMLAnchorElement>(
          "a[href]",
        );
        // The frame can't open windows itself
        if (link && /^https?:$/.test(link.protocol)) {
          e.preventDefault();
          window.open(link.href, "_blank", "noopener,noreferrer");
        }
      });
    });
    rendition.on("relocated", this.onMoved);
    rendition.on("keydown", this.onKey);
    rendition.on("touchstart", (e: TouchEvent) => {
      const point = e.changedTouches[0];
      this.touch =
        e.touches.length === 1
          ? { x: point.screenX, y: point.screenY }
          : undefined;
    });
    rendition.on("touchend", (e: TouchEvent, contents: { window: Window }) => {
      const point = e.changedTouches[0];
      const x = point.screenX - (this.touch?.x ?? point.screenX);
      const y = point.screenY - (this.touch?.y ?? point.screenY);
      const selecting = contents.window.getSelection()?.toString();
      if (!selecting && Math.abs(x) > 48 && Math.abs(x) > 2 * Math.abs(y)) {
        this.turn(x < 0 ? 1 : -1);
      }
    });
    const place = loadProgress(this.mediaId)?.place;
    try {
      await rendition.display(place);
    } catch {
      // The file was replaced and no longer has this place
      await rendition.display();
    }
    this.chapters = book.navigation.toc;
    this.stage = "ready";
  }

  private applySettings() {
    this.rendition?.themes.select(this.theme);
    this.rendition?.themes.fontSize(`${this.size}%`);
  }

  private change(settings: { size?: number; theme?: ReaderTheme }) {
    this.size = clampTextSize(settings.size ?? this.size);
    this.theme = settings.theme ?? this.theme;
    this.applySettings();
    saveReaderSettings({ size: this.size, theme: this.theme });
  }

  private readonly onMoved = (location: Rendition["location"]) => {
    const { start, end } = location;
    this.atStart = location.atStart;
    this.atEnd = location.atEnd;
    // Close enough, and unlike an exact count it needs no scan of the book
    const sections =
      (this.book?.spine as unknown as { length: number } | undefined)?.length ??
      1;
    this.percent = location.atEnd
      ? 100
      : Math.floor(
          ((end.index + end.displayed.page / (end.displayed.total || 1)) /
            sections) *
            100,
        );
    saveProgress(this.mediaId, { place: start.cfi });
  };

  private turn(step: 1 | -1) {
    this.panel = "";
    void (step === 1 ? this.rendition?.next() : this.rendition?.prev());
  }

  private readonly onKey = (e: KeyboardEvent) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Escape") {
      this.panel = "";
      return;
    }
    // Arrow keys belong to an open panel
    if (this.panel || this.stage !== "ready") return;
    if (e.key === "ArrowRight" || e.key === "PageDown") this.turn(1);
    else if (e.key === "ArrowLeft" || e.key === "PageUp") this.turn(-1);
    else return;
    e.preventDefault();
  };

  private chapterList(items: NavItem[]): unknown {
    return html`<ul>
      ${items.map(
        (item) =>
          html`<li>
            <button
              @click=${() => {
                this.panel = "";
                void this.rendition?.display(item.href);
              }}
            >
              ${item.label.trim()}
            </button>
            ${item.subitems?.length ? this.chapterList(item.subitems) : nothing}
          </li>`,
      )}
    </ul>`;
  }

  private settingsPanel() {
    const names: Record<ReaderTheme, string> = {
      light: msg("Light"),
      sepia: msg("Sepia"),
      dark: msg("Dark"),
    };
    return html`<h2>${msg("Text size")}</h2>
      <div class="row">
        <button
          aria-label=${msg("Smaller text")}
          ?disabled=${this.size <= MIN_TEXT_SIZE}
          @click=${() => this.change({ size: this.size - 10 })}
        >
          A−
        </button>
        <span aria-live="polite">${this.size}%</span>
        <button
          aria-label=${msg("Larger text")}
          ?disabled=${this.size >= MAX_TEXT_SIZE}
          @click=${() => this.change({ size: this.size + 10 })}
        >
          A+
        </button>
      </div>
      <h2>${msg("Background")}</h2>
      <div class="row">
        ${READER_THEMES.map(
          (name) =>
            html`<button
              class="swatch"
              style="--swatch:${PAPER[name].page};--swatch-text:${PAPER[name]
                .text}"
              aria-pressed=${this.theme === name}
              @click=${() => this.change({ theme: name })}
            >
              ${names[name]}
            </button>`,
        )}
      </div>`;
  }

  private notice() {
    if (this.stage === "ready") return nothing;
    if (this.stage === "loading") {
      return html`<p class="notice" role="status">
        ${this.loaded
          ? msg(str`Opening the book… ${this.loaded}%`)
          : msg("Opening the book…")}
      </p>`;
    }
    return html`<div class="notice" role="alert">
      ${this.stage === "missing"
        ? msg("This book isn't available.")
        : msg("This book could not be opened.")}
      ${this.stage === "broken"
        ? html`<button @click=${async () => this.open()}>
            ${msg("Retry")}
          </button>`
        : nothing}
      ${this.stage === "broken" && this.details?.allowDownload
        ? html`<a class="button" href="${this.source}/content?download=1"
            >${symbolIcon("download")}${msg("Download")}</a
          >`
        : nothing}
    </div>`;
  }

  render() {
    const ready = this.stage === "ready";
    const toggle = (panel: "contents" | "settings") => () => {
      this.panel = this.panel === panel ? "" : panel;
    };
    return html`
      <btrix-document-title
        title=${this.details?.title ?? msg("E-books")}
      ></btrix-document-title>
      <header>
        <a class="button" href=${buildLibraryHref({ kind: "ebook" })}>
          ${symbolIcon("left")}<span class="wide">${msg("E-books")}</span>
        </a>
        <h1>${this.details?.title}</h1>
        <button
          aria-expanded=${this.panel === "contents"}
          ?disabled=${!ready || !this.chapters.length}
          @click=${toggle("contents")}
        >
          ${symbolIcon("list")}<span class="wide">${msg("Contents")}</span>
        </button>
        <button
          aria-label=${msg("Text and background")}
          aria-expanded=${this.panel === "settings"}
          ?disabled=${!ready}
          @click=${toggle("settings")}
        >
          Aa
        </button>
        ${this.panel
          ? html`<div class="panel">
              ${this.panel === "contents"
                ? this.chapterList(this.chapters)
                : this.settingsPanel()}
            </div>`
          : nothing}
      </header>
      <main>
        <div id="book"></div>
        ${this.notice()}
      </main>
      <footer>
        <button
          ?disabled=${!ready || this.atStart}
          @click=${() => this.turn(-1)}
        >
          ${symbolIcon("left")}${msg("Previous page")}
        </button>
        <span>${ready ? `${this.percent}%` : nothing}</span>
        <button ?disabled=${!ready || this.atEnd} @click=${() => this.turn(1)}>
          ${msg("Next page")}${symbolIcon("right")}
        </button>
      </footer>
    `;
  }
}
