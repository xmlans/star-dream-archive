import { localized, msg } from "@lit/localize";
import { html, nothing, type PropertyValues } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import { CollectionThumbnail } from "@/features/collections/collection-thumbnail";
import {
  DEFAULT_SITE_NAME,
  TELEGRAM_CHANNEL_URL,
  TELEGRAM_DIRECT_URL,
} from "@/features/sd/branding-helpers";
import { portalStyles, symbolIcon } from "@/features/sd/portal-design";
import { guideTopics } from "@/features/sd/portal-guide";
import {
  buildCollectionHref,
  buildCollectionThumbnailUrl,
  buildLibraryHref,
  buildLibrarySearchApiUrl,
  buildLibrarySearchHref,
  buildMediaApiUrl,
  buildPortalPageHref,
  buildPublicCapturesApiUrl,
  buildPublicCollectionsApiUrl,
  buildPublicSearchApiUrl,
  buildPublicSearchHref,
  buildReplayUrl,
  formatArchiveBytes,
  groupCapturesByYearMonth,
  mediaServiceHref,
  parseCaptureTimestamp,
  parseCollectionsPageParams,
  parseLibraryParams,
  parseSearchPageParams,
  type LibrarySearchResponse,
  type MediaItem,
  type MediaKind,
  type PortalCollectionSummary,
  type PortalResponse,
  type PublicCaptureItem,
  type PublicCapturesResponse,
  type PublicCollectionsResponse,
  type PublicMediaResponse,
  type PublicSearchResponse,
} from "@/features/sd/portal-helpers";

import "@/features/sd/audio-player";
import "@/features/sd/external-links-list";

type Result =
  | PortalResponse
  | PublicCapturesResponse
  | PublicSearchResponse
  | PublicCollectionsResponse
  | PublicMediaResponse
  | LibrarySearchResponse;

@customElement("btrix-sd-portal")
@localized()
export class SdPortal extends BtrixElement {
  static styles = portalStyles;

  @property() path = "/";
  @state() private result?: Result;
  @state() private failure = 0;
  @state() private scope: "web" | MediaKind | "all" = "web";
  private pending?: AbortController;

  protected willUpdate(changes: PropertyValues<this>) {
    if (changes.has("path")) void this.load();
  }

  protected firstUpdated() {
    // The browser can't find anchors inside a shadow root by itself.
    const topic = window.location.hash.slice(1);
    if (this.guide && topic) {
      this.renderRoot
        .querySelector(`#${CSS.escape(topic)}`)
        ?.scrollIntoView({ block: "center" });
    }
  }

  disconnectedCallback() {
    this.pending?.abort();
    super.disconnectedCallback();
  }

  private get directory() {
    return this.path.split("?")[0].replace(/\/$/, "") === "/collections";
  }

  private get library() {
    return this.path.split("?")[0].replace(/\/$/, "") === "/library"
      ? parseLibraryParams(this.query)
      : null;
  }

  private get guide() {
    return this.path.split("?")[0].replace(/\/$/, "") === "/guide";
  }

  private get query() {
    return new URL(this.path, window.location.origin).search;
  }

  private async load() {
    this.pending?.abort();
    const request = new AbortController();
    this.pending = request;
    this.result = undefined;
    this.failure = 0;
    if (this.guide) return;
    const search = parseSearchPageParams(this.query);
    let endpoint: string;
    if (this.library) {
      endpoint = buildMediaApiUrl(this.library);
    } else if (this.directory) {
      endpoint = buildPublicCollectionsApiUrl(
        parseCollectionsPageParams(this.query),
      );
    } else if (this.path.split("?")[0] === "/") {
      endpoint = "/api/sd/public/portal";
    } else if (search.mode === "url") {
      endpoint = buildPublicCapturesApiUrl(search);
    } else if (search.mode === "all") {
      endpoint = buildLibrarySearchApiUrl(search.q);
    } else if (search.mode === "keyword") {
      endpoint = buildPublicSearchApiUrl(search);
    } else {
      return;
    }
    try {
      const response = await fetch(endpoint, { signal: request.signal });
      if (!response.ok) {
        if (!request.signal.aborted) this.failure = response.status;
        return;
      }
      const result = (await response.json()) as Result;
      if (!request.signal.aborted) this.result = result;
    } catch {
      if (!request.signal.aborted) this.failure = 500;
    }
  }

  private searchForm(compact = false) {
    const search = parseSearchPageParams(this.query);
    const library = this.library;
    const scope = compact
      ? this.scope
      : (library?.kind ?? (search.mode === "all" ? "all" : "web"));
    const label =
      scope === "web"
        ? msg("URL or page title")
        : scope === "all"
          ? msg("Search web, e-books, or audiobooks")
          : msg("Title or author");
    return html`<form
      role="search"
      @submit=${(event: SubmitEvent) => {
        event.preventDefault();
        const form = new FormData(event.currentTarget as HTMLFormElement);
        const q = String(form.get("q") || "");
        window.location.assign(
          scope === "all"
            ? buildLibrarySearchHref(q)
            : scope === "web"
              ? buildPublicSearchHref(q, { prefix: form.has("prefix") })
              : buildLibraryHref({ kind: scope, q }),
        );
      }}
    >
      <label class="sr" for="query">${label}</label>
      <div class="query">
        ${compact
          ? html`<select
              name="scope"
              aria-label=${msg("Search in")}
              @change=${(e: Event) => {
                const kind = (e.currentTarget as HTMLSelectElement).value;
                this.scope =
                  kind === "all" || kind === "ebook" || kind === "audiobook"
                    ? kind
                    : "web";
              }}
            >
              <option value="web" ?selected=${scope === "web"}>
                ${msg("Web")}
              </option>
              <option value="all" ?selected=${scope === "all"}>
                ${msg("All")}
              </option>
              <option value="ebook" ?selected=${scope === "ebook"}>
                ${msg("E-books")}
              </option>
              <option value="audiobook" ?selected=${scope === "audiobook"}>
                ${msg("Audiobooks")}
              </option>
            </select>`
          : nothing}
        <input
          id="query"
          name="q"
          type="search"
          ?required=${scope === "web" || scope === "all"}
          maxlength=${scope === "web" ? 8192 : 200}
          placeholder=${label}
          .value=${library?.q ?? (search.url || search.q)}
        />
        <button type="submit" aria-label=${msg("Search")}>
          ${symbolIcon("search")}<span>${msg("Search")}</span>
        </button>
      </div>
      ${compact || library || scope === "all"
        ? nothing
        : html`<label class="prefix">
            <input type="checkbox" name="prefix" ?checked=${search.prefix} />
            ${msg("Include URLs with this prefix")}
          </label>`}
    </form>`;
  }

  private hero(home?: PortalResponse) {
    return html`<section class="hero">
      <h1>
        ${home?.siteName ||
        this.appState.branding?.siteName ||
        DEFAULT_SITE_NAME}
      </h1>
      ${home?.portalIntro ? html`<p>${home.portalIntro}</p>` : nothing}
      ${this.searchForm(true)}
      <div class="telegram">
        <a
          href=${TELEGRAM_CHANNEL_URL}
          target="_blank"
          rel="noopener noreferrer"
        >
          ${symbolIcon("plane")}${msg("Subscribe on Telegram for updates")}</a
        >
        <span aria-hidden="true">·</span>
        <a
          href=${TELEGRAM_DIRECT_URL}
          target="_blank"
          rel="noopener noreferrer"
        >
          ${msg("Request an archive")}</a
        >
      </div>
    </section>`;
  }

  private newcomers() {
    return html`<section class="wrap newcomers" aria-labelledby="newcomers">
      <div class="heading">
        <h2 id="newcomers">${msg("New to the archive?")}</h2>
        <a href="/guide">${msg("Read the guide")} →</a>
      </div>
      <ul>
        ${guideTopics().map(
          ({ id, icon, title }) =>
            html`<li>
              <a href="/guide#${id}"
                ><span class="tile">${symbolIcon(icon)}</span
                ><span>${title}</span></a
              >
            </li>`,
        )}
      </ul>
    </section>`;
  }

  private guidePage() {
    const active = window.location.hash.slice(1);
    return html`<div class="guide">
      ${guideTopics().map(({ id, icon, title, steps, link }) => {
        const external = link.href.startsWith("https:");
        return html`<section id=${id} class=${id === active ? "active" : ""}>
          <h2><span class="tile">${symbolIcon(icon)}</span>${title}</h2>
          <ul>
            ${steps.map((step) => html`<li>${step}</li>`)}
          </ul>
          <a
            href=${link.href}
            target=${external ? "_blank" : "_self"}
            rel="noopener noreferrer"
          >
            ${link.label} ${external ? "↗" : "→"}</a
          >
        </section>`;
      })}
    </div>`;
  }

  private highlights(data: PortalResponse) {
    const { stats, featuredCollections, recentCollections } = data;
    const locale = document.documentElement.lang || undefined;
    const featured = featuredCollections.length > 0;
    const items = featured ? featuredCollections : recentCollections;
    const groups = stats?.byType;
    const count = (n?: number | null) => n?.toLocaleString(locale) ?? "—";
    const size = (n?: number | null) =>
      n == null ? "—" : formatArchiveBytes(n, locale);
    return html` <h2 class="stats-title" id="site-stats">
        ${msg("Site statistics")}
      </h2>
      <div class="stats" role="group" aria-labelledby="site-stats">
        <section>
          <h3>${msg("Storage")}</h3>
          <dl>
            <div class="total">
              <dt>${symbolIcon("bytes")}${msg("Total archived size")}</dt>
              <dd>${size(stats?.bytes)}</dd>
            </div>
            <div class="crawl">
              <dt>
                ${symbolIcon("crawl")}${count(groups?.crawl.items)}
                ${msg("Crawls")}
              </dt>
              <dd>${size(groups?.crawl.bytes)}</dd>
            </div>
            <div class="upload">
              <dt>
                ${symbolIcon("upload")}${count(groups?.upload.items)}
                ${msg("Uploads")}
              </dt>
              <dd>${size(groups?.upload.bytes)}</dd>
            </div>
          </dl>
        </section>
        <section>
          <h3>${msg("Web archiving")}</h3>
          <dl>
            <div class="total">
              <dt>${symbolIcon("pages")}${msg("Total pages archived")}</dt>
              <dd>${count(stats?.pages)}</dd>
            </div>
            <div class="crawl">
              <dt>${symbolIcon("pages")}${msg("Pages Crawled")}</dt>
              <dd>${count(groups?.crawl.pages)}</dd>
            </div>
            <div class="upload">
              <dt>${symbolIcon("pages")}${msg("Pages Uploaded")}</dt>
              <dd>${count(groups?.upload.pages)}</dd>
            </div>
          </dl>
        </section>
        <section>
          <h3>${msg("Collection overview")}</h3>
          <dl>
            <div class="total">
              <dt>${symbolIcon("archive")}${msg("Archived Items")}</dt>
              <dd>
                ${count(
                  groups ? groups.crawl.items + groups.upload.items : null,
                )}
              </dd>
            </div>
            <div>
              <dt>
                ${symbolIcon("collections")}<a href="/collections"
                  >${msg("Public collections")} →</a
                >
              </dt>
              <dd>${count(stats?.collections)}</dd>
            </div>
            <div class="shared">
              <dt>
                ${symbolIcon("download")}${msg("Downloadable collections")}
              </dt>
              <dd>${count(stats?.downloadable)}</dd>
            </div>
          </dl>
        </section>
      </div>
      <div class="featured">
        <div class="heading">
          <h2>
            ${featured
              ? html`${symbolIcon("star")}${msg("Featured collections")}`
              : msg("Recently updated")}
          </h2>
          <a href="/collections">${msg("View all collections")} →</a>
        </div>
        ${this.collections(items, featured)}
      </div>`;
  }

  private collections(items: PortalCollectionSummary[], lead = false) {
    if (!items.length)
      return html`<p class="feedback">${msg("No collections found.")}</p>`;
    // The first featured card spans the row, so avoid leaving a gap below it.
    const rest = items.length - 1;
    const columns = rest === 2 || rest === 4 ? 2 : rest === 1 ? 1 : 3;
    return html`<ul
      class=${lead ? "cards lead" : "cards"}
      style="--cols:${columns}"
    >
      ${items.map((item) => {
        const thumbnail =
          Object.entries(CollectionThumbnail.Variants).find(
            ([name]) => name === item.defaultThumbnailName,
          )?.[1].path ||
          (item.hasThumbnail && item.orgSlug
            ? buildCollectionThumbnailUrl(
                item.orgSlug,
                item.slug,
                item.modified,
              )
            : undefined);
        return html`<li>
          <a href=${buildCollectionHref(item.orgSlug || item.oid, item.slug)}>
            <btrix-collection-thumbnail
              .src=${thumbnail}
              aria-hidden="true"
            ></btrix-collection-thumbnail>
            <div class="card-body">
              ${item.orgName
                ? html`<span class="org">${item.orgName}</span>`
                : nothing}
              <h3>${item.name}</h3>
              ${item.caption || item.description
                ? html`<p>${item.caption || item.description}</p>`
                : nothing}
              <span class="pages"
                >${symbolIcon("pages")}${msg("Pages")} ${item.pageCount}</span
              >
            </div>
          </a>
        </li>`;
      })}
    </ul>`;
  }

  private filters(data: PublicCollectionsResponse) {
    const params = parseCollectionsPageParams(this.query);
    return html`<form class="filters" action="/collections" method="get">
      <input
        type="search"
        name="q"
        .value=${params.q}
        aria-label=${msg("Collection name")}
        placeholder=${msg("Collection name")}
      />
      <select name="org" aria-label=${msg("Organization")}>
        <option value="">${msg("All organizations")}</option>
        ${data.orgs?.map(
          (org) =>
            html`<option
              value=${org.oid}
              ?selected=${org.oid === params.org || org.slug === params.org}
            >
              ${org.name}
            </option>`,
        )}
      </select>
      <select name="sort" aria-label=${msg("Sort by")}>
        <option value="modified">${msg("Recently updated")}</option>
        <option value="name" ?selected=${params.sort === "name"}>
          ${msg("Name")}
        </option>
      </select>
      <button type="submit">${msg("Search")}</button>
    </form>`;
  }

  private snapshot(item: PublicCaptureItem) {
    const time = parseCaptureTimestamp(item.ts);
    if (!time) return nothing;
    const iso = new Date(time.ms).toISOString();
    return html`<article>
      <time datetime=${iso}>${iso.slice(0, 19).replace("T", " ")} UTC</time>
      <h3>${item.title || item.url}</h3>
      <p>${item.url}</p>
      ${item.collections?.map(
        (coll) =>
          html`<a
            href=${buildReplayUrl(
              item.orgSlug || item.oid || "",
              coll.slug || coll.id,
              item.url,
              item.ts,
            )}
          >
            ${msg("Replay")} · ${item.orgName} / ${coll.name}</a
          >`,
      )}
      ${item.externalLinks?.length
        ? html`<btrix-sd-external-links-list
            .links=${item.externalLinks}
          ></btrix-sd-external-links-list>`
        : nothing}
    </article>`;
  }

  private calendar(data: PublicCapturesResponse) {
    const params = parseSearchPageParams(this.query);
    const yearLink = (year: number | null) =>
      buildPortalPageHref({ ...params, year, page: 1 });
    return html`<nav class="years">
        <a
          aria-current=${params.year == null ? "page" : "false"}
          href=${yearLink(null)}
          >${msg("All years")}</a
        >
        ${data.years.map(
          ({ year, count }) =>
            html`<a
              href=${yearLink(year)}
              aria-current=${params.year === year ? "page" : "false"}
              >${year} (${count})</a
            >`,
        )}
      </nav>
      ${groupCapturesByYearMonth(data.items).map(({ year, months }) =>
        months.map(({ month, items }) => {
          const start = new Date(Date.UTC(year, month - 1, 1));
          const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
          const byDay = new Map<number, PublicCaptureItem[]>();
          for (const item of items) {
            const day = parseCaptureTimestamp(item.ts)?.day;
            if (!day) continue;
            if (!byDay.has(day)) byDay.set(day, []);
            byDay.get(day)?.push(item);
          }
          return html`<section class="month">
            <h2>${year} / ${month}</h2>
            <div class="calendar">
              ${Array.from(
                { length: 7 },
                (_, i) =>
                  html`<span
                    >${new Date(Date.UTC(2023, 0, 1 + i)).toLocaleDateString(
                      document.documentElement.lang || undefined,
                      { weekday: "short", timeZone: "UTC" },
                    )}</span
                  >`,
              )}
              ${Array.from(
                { length: start.getUTCDay() },
                () => html`<span></span>`,
              )}
              ${Array.from({ length: days }, (_, i) =>
                byDay.has(i + 1)
                  ? html`<button
                      @click=${() =>
                        this.renderRoot
                          .querySelector(
                            "#day-" + year + "-" + month + "-" + (i + 1),
                          )
                          ?.scrollIntoView()}
                    >
                      ${i + 1} (${byDay.get(i + 1)?.length})
                    </button>`
                  : html`<span>${i + 1}</span>`,
              )}
            </div>
            ${Array.from(
              byDay,
              ([day, captures]) =>
                html`<div id="day-${year}-${month}-${day}">
                  ${captures.map((item) => this.snapshot(item))}
                </div>`,
            )}
          </section>`;
        }),
      )}`;
  }

  private mediaItem(item: MediaItem) {
    const src = `/api/sd/public/media/${encodeURIComponent(item.id)}/content`;
    const audio = item.format === "mp3" || item.format === "m4b";
    return html`<li class="media-item">
      <span class="media-icon" aria-hidden="true">
        ${symbolIcon(audio ? "headphones" : "book")}
        ${item.format.toUpperCase()}
      </span>
      <div class="media-info">
        <h2>${item.title}</h2>
        <p>
          ${[
            item.authors.join(", "),
            item.orgName,
            formatArchiveBytes(
              item.size,
              document.documentElement.lang || undefined,
            ),
          ]
            .filter(Boolean)
            .join(" · ")}
        </p>
        ${item.description
          ? html`<p class="description">${item.description}</p>`
          : nothing}
      </div>
      <div class="media-actions">
        ${audio
          ? html`<btrix-sd-audio
              mediaId=${item.id}
              name=${item.title}
              src=${src}
              ?allowDownload=${item.allowDownload}
            ></btrix-sd-audio>`
          : item.format === "pdf"
            ? html`<a href=${src} target="_blank" rel="noopener noreferrer"
                >${msg("Read PDF")} ↗</a
              >`
            : html`<a href=${`/library/read/${encodeURIComponent(item.id)}`}
                >${symbolIcon("book")}${msg("Read online")}</a
              >`}
        ${item.allowDownload
          ? html`<a download href=${src + "?download=1"}>
              ${symbolIcon("download")}${msg("Download")}</a
            >`
          : nothing}
      </div>
    </li>`;
  }

  private mediaList(data: PublicMediaResponse) {
    const params = parseLibraryParams(this.query);
    const href = (page: number) => buildLibraryHref({ ...params, page });
    const service = mediaServiceHref(data.serviceUrl);
    return html` <div class="heading">
        <p>${msg("Results")} · ${data.total}</p>
        ${service
          ? html`<a
              class="service"
              href=${service}
              rel="noopener noreferrer"
              target="_blank"
            >
              ${data.kind === "ebook"
                ? msg("Open Calibre-Web")
                : msg("Open Audiobookshelf")}
              ↗</a
            >`
          : nothing}
      </div>
      ${data.items.length
        ? html`<ul class="media-list">
            ${data.items.map((item) => this.mediaItem(item))}
          </ul>`
        : html`<p class="feedback">
            ${params.q
              ? msg("No matching titles.")
              : msg("No titles available.")}
            ${params.q || data.page > 1
              ? html`<a href=${buildLibraryHref({ kind: params.kind })}
                  >${msg("Browse all titles")}</a
                >`
              : nothing}
          </p>`}
      <nav class="paging">
        ${data.page > 1
          ? html`<a href=${href(data.page - 1)}>${msg("Previous")}</a>`
          : nothing}
        ${data.page * data.pageSize < data.total
          ? html`<a href=${href(data.page + 1)}>${msg("Next")}</a>`
          : nothing}
      </nav>`;
  }

  private librarySearchResults(data: LibrarySearchResponse) {
    return html` <p class="results">${msg("Results")} · ${data.total}</p>
      <section class="search-group">
        <div class="heading">
          <h2>
            ${symbolIcon("pages")}${msg("Web captures")} · ${data.web.total}
          </h2>
          ${data.web.total > 0
            ? html`<a
                href=${buildPortalPageHref({ path: "/search", q: data.q })}
              >
                ${msg("View all web results")} →</a
              >`
            : nothing}
        </div>
        ${data.web.items.length
          ? data.web.items.map((item) => this.snapshot(item))
          : html`<p class="feedback">${msg("No matching web captures.")}</p>`}
      </section>
      <section class="search-group">
        <div class="heading">
          <h2>${symbolIcon("book")}${msg("E-books")} · ${data.ebook.total}</h2>
          ${data.ebook.total > 0
            ? html`<a href=${buildLibraryHref({ kind: "ebook", q: data.q })}>
                ${msg("View all e-books")} →</a
              >`
            : nothing}
        </div>
        ${data.ebook.items.length
          ? html`<ul class="media-list">
              ${data.ebook.items.map((item) => this.mediaItem(item))}
            </ul>`
          : html`<p class="feedback">${msg("No matching titles.")}</p>`}
      </section>
      <section class="search-group">
        <div class="heading">
          <h2>
            ${symbolIcon("headphones")}${msg("Audiobooks")} ·
            ${data.audiobook.total}
          </h2>
          ${data.audiobook.total > 0
            ? html`<a
                href=${buildLibraryHref({ kind: "audiobook", q: data.q })}
              >
                ${msg("View all audiobooks")} →</a
              >`
            : nothing}
        </div>
        ${data.audiobook.items.length
          ? html`<ul class="media-list">
              ${data.audiobook.items.map((item) => this.mediaItem(item))}
            </ul>`
          : html`<p class="feedback">${msg("No matching titles.")}</p>`}
      </section>`;
  }

  private content(data: Result) {
    if ("featuredCollections" in data) return this.highlights(data);
    if ("kind" in data) return this.mediaList(data);
    if ("web" in data) return this.librarySearchResults(data);
    const params = this.directory
      ? parseCollectionsPageParams(this.query)
      : parseSearchPageParams(this.query);
    const link = (page: number) => buildPortalPageHref({ ...params, page });
    return html` ${this.directory
        ? this.filters(data as PublicCollectionsResponse)
        : nothing}
      <p class="results">${msg("Results")} · ${data.total}</p>
      ${"years" in data
        ? this.calendar(data)
        : this.directory
          ? this.collections((data as PublicCollectionsResponse).items)
          : (data as PublicSearchResponse).items.map((item) =>
              this.snapshot(item),
            )}
      <nav class="paging">
        ${data.page > 1
          ? html`<a href=${link(data.page - 1)}>${msg("Previous")}</a>`
          : nothing}
        ${data.page * data.pageSize < (data.total ?? 0)
          ? html`<a href=${link(data.page + 1)}>${msg("Next")}</a>`
          : nothing}
      </nav>`;
  }

  render() {
    const home = this.path.split("?")[0] === "/";
    const library = this.library;
    const guide = this.guide;
    const pageTitle = guide
      ? msg("Guide")
      : this.directory
        ? msg("Public collections")
        : library?.kind === "ebook"
          ? msg("E-books")
          : library?.kind === "audiobook"
            ? msg("Audiobooks")
            : msg("Search archives");
    const data =
      this.result && "featuredCollections" in this.result
        ? this.result
        : undefined;
    const idle =
      this.path.startsWith("/search") &&
      parseSearchPageParams(this.query).mode === "idle";
    return html` ${home
        ? nothing
        : html`<btrix-document-title
            title=${pageTitle}
          ></btrix-document-title>`}
      <nav class="mast">
        <a href="/" aria-current=${home ? "page" : "false"}>${msg("Home")}</a>
        <a
          href="/search"
          aria-current=${!home && !this.directory && !library && !guide
            ? "page"
            : "false"}
          >${symbolIcon("pages")}${msg("Web")}</a
        >
        <a
          href=${buildLibraryHref({ kind: "ebook" })}
          aria-current=${library?.kind === "ebook" ? "page" : "false"}
          >${symbolIcon("book")}${msg("E-books")}</a
        >
        <a
          href=${buildLibraryHref({ kind: "audiobook" })}
          aria-current=${library?.kind === "audiobook" ? "page" : "false"}
          >${symbolIcon("headphones")}${msg("Audiobooks")}</a
        >
        <a href="/collections" aria-current=${this.directory ? "page" : "false"}
          >${symbolIcon("collections")}${msg("Public collections")}</a
        >
        <a href="/guide" aria-current=${guide ? "page" : "false"}
          >${msg("Guide")}</a
        >
        <slot name="tools"></slot>
      </nav>
      ${home ? html`${this.hero(data)}${this.newcomers()}` : nothing}
      <section class="wrap">
        ${home
          ? nothing
          : html`<header class="band">
              <h1>${pageTitle}</h1>
              ${this.directory || guide ? nothing : this.searchForm()}
            </header>`}
        ${guide
          ? this.guidePage()
          : html`<div aria-live="polite">
              ${this.failure
                ? html`<p class="feedback" role="alert">
                      ${this.failure === 429
                        ? msg("Too many requests. Try again shortly.")
                        : msg("Could not load archives.")}
                    </p>
                    <button class="link" @click=${() => void this.load()}>
                      ${msg("Retry")}
                    </button>`
                : this.result
                  ? this.content(this.result)
                  : idle
                    ? nothing
                    : html`<p class="feedback">${msg("Loading…")}</p>`}
            </div>`}
      </section>`;
  }
}
