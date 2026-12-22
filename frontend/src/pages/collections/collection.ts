import { provide } from "@lit/context";
import { localized, msg } from "@lit/localize";
import { Task } from "@lit/task";
import { html, nothing, type TemplateResult } from "lit";
import { customElement, property, state } from "lit/decorators.js";
import { ifDefined } from "lit/directives/if-defined.js";
import { when } from "lit/directives/when.js";
import type { ReplayWebPage, RwpUrlChangeEvent } from "replaywebpage";

import { BtrixElement } from "@/classes/BtrixElement";
import { collectionRwpContext } from "@/features/collections/context/collection-rwp";
import { injectRwpStyles } from "@/features/collections/helpers/injectRwpStyles";
import { SelectCollectionAccess } from "@/features/collections/select-collection-access";
import { rwpSkeleton } from "@/features/collections/templates/rwp-skeleton";
import type { SiteDownload } from "@/features/sd/site-download";
import { metadataColumn } from "@/layouts/collections/metadataColumn";
import { page } from "@/layouts/page";
import { type CollectionSavedEvent } from "@/pages/org/collection-detail/types";
import { CommonTab, OrgTab, RouteNamespace } from "@/routes";
import { CollectionAccess, type PublicCollection } from "@/types/collection";
import { formatRwpTimestamp } from "@/utils/replay";

import "@/features/collections/collection-page-header";
import "@/features/sd/external-links-list";
import "@/features/sd/site-download";

enum PublicTab {
  Replay = "replay",
  About = "about",
}

@localized()
@customElement("btrix-collection")
export class Collection extends BtrixElement {
  @provide({ context: collectionRwpContext })
  @state()
  private replayEmbed?: ReplayWebPage | null;

  @property({ type: String })
  orgSlug?: string;

  @property({ type: String })
  collectionSlug?: string;

  @property({ type: String })
  tab: PublicTab | string = PublicTab.Replay;

  @state()
  private showEditDialog = false;

  get canEditCollection() {
    return this.orgSlug === this.orgSlugState && this.appState.isCrawler;
  }

  get privatePageUrl() {
    return `${this.navigate.orgBasePath}/${OrgTab.Collections}/${CommonTab.View}/${this.collection.value?.id ?? ""}`;
  }

  // A getter, so that the labels follow a language change
  private get tabLabels(): Record<
    PublicTab,
    { icon: { name: string; library: string }; text: string }
  > {
    return {
      [PublicTab.Replay]: {
        icon: { name: "collection-play", library: "default" },
        text: msg("Browse Collection"),
      },
      [PublicTab.About]: {
        icon: { name: "info-square-fill", library: "default" },
        text: msg("About This Collection"),
      },
    };
  }

  private readonly collection = new Task(this, {
    task: async ([orgSlug, collectionSlug]) => {
      if (!orgSlug || !collectionSlug)
        throw new Error("orgSlug and collection required");
      const collection = await this.fetchCollection({
        orgSlug,
        collectionSlug,
      });

      if (collection.slug !== collectionSlug) {
        this.navigate.to(
          `/${RouteNamespace.PublicOrgs}/${this.orgSlug}/collections/${collection.slug}`,
        );
      }

      if (
        !collection.crawlCount &&
        (this.tab as unknown) === PublicTab.Replay
      ) {
        this.tab = PublicTab.About;
      }

      return collection;
    },
    args: () => [this.orgSlug, this.collectionSlug] as const,
  });

  render() {
    return html`
      ${this.collection.render({
        complete: this.renderComplete,
        pending: () =>
          this.collection.value
            ? this.renderComplete(this.collection.value)
            : // TODO Add skeleton layout
              nothing,
        error: this.renderError,
      })}
      ${when(
        this.collection.value,
        (collection) =>
          html`<btrix-collection-edit-dialog
            .collection=${collection}
            ?open=${this.showEditDialog}
            @sl-hide=${() => (this.showEditDialog = false)}
            @btrix-collection-saved=${async (e: CollectionSavedEvent) => {
              if (e.detail.access === CollectionAccess.Private) {
                // Redirect to private page
                this.navigate.to(this.privatePageUrl);
              } else {
                void this.collection.run();
              }
            }}
          ></btrix-collection-edit-dialog>`,
      )}
    `;
  }

  private renderActions() {
    const collection = this.collection.value;

    if (!collection) return;

    return html`<div class="-mb-3 flex justify-end gap-2">
      <btrix-popover placement="bottom">
        <div slot="content">
          <div class="text-sm font-semibold">
            ${SelectCollectionAccess.Options[collection.access].label}
          </div>
          <p>${SelectCollectionAccess.Options[collection.access].detail}</p>
        </div>
        <sl-button
          size="small"
          @click=${() => {
            this.showEditDialog = true;
          }}
        >
          <sl-icon
            slot="prefix"
            name=${SelectCollectionAccess.Options[collection.access].icon}
          ></sl-icon>
          ${msg("Share")}
        </sl-button>
      </btrix-popover>
      <sl-button
        variant="primary"
        size="small"
        href=${this.privatePageUrl}
        @click=${this.navigate.link}
      >
        <sl-icon slot="prefix" name="gear"></sl-icon>
        ${msg("Manage")}
      </sl-button>
    </div>`;
  }

  private readonly renderComplete = (collection: PublicCollection) => {
    const header: Parameters<typeof page>[0] = {
      breadcrumbs:
        collection.orgPublicProfile || collection.oid === this.orgId
          ? [
              {
                href: `/${RouteNamespace.PublicOrgs}/${this.orgSlug}`,
                content: collection.orgName,
              },
            ]
          : this.appState.branding?.homepage === "portal"
            ? [{ href: "/collections", content: msg("Public collections") }]
            : undefined,
      title: collection.name,
      content: html`<btrix-collection-page-header
        class="block rounded-[40px] [background:var(--sd-band)] p-5 lg:p-7"
        context="public"
        ?canEdit=${this.canEditCollection}
        collectionId=${collection.id}
        collectionName=${collection.name}
        slug=${collection.slug}
        caption=${collection.caption ?? ""}
        access=${collection.access}
        collectionSize=${collection.totalSize}
        homeUrl=${collection.homeUrl || ""}
        homeUrlTs=${collection.homeUrlTs || ""}
        thumbnailName=${collection.defaultThumbnailName || ""}
        thumbnailPath=${collection.thumbnail?.path || ""}
        .thumbnailSource=${collection.thumbnailSource}
        pageCount=${collection.pageCount}
        ?allowPublicDownload=${collection.allowPublicDownload}
        @btrix-collection-saved=${(e: CollectionSavedEvent) => {
          e.stopPropagation();
          void this.collection.run();
        }}
      ></btrix-collection-page-header>`,
      aside: this.canEditCollection ? this.renderActions() : undefined,
    };

    const panel = (tab: PublicTab, content: TemplateResult) => html`
      <div
        class=${(this.tab as PublicTab) !== tab
          ? "offscreen"
          : "flex-1 flex flex-col"}
      >
        ${content}
      </div>
    `;

    return html`
      ${page(
        header,
        () => html`
          <nav class="my-3 flex flex-wrap items-center gap-2">
            ${when(collection.crawlCount, () =>
              this.renderTab(PublicTab.Replay),
            )}
            ${this.renderTab(PublicTab.About)}
            <btrix-sd-site-download
              org=${this.orgSlug || ""}
              collection=${collection.slug}
              .allowed=${Boolean(
                collection.crawlCount &&
                collection.allowPublicDownload &&
                this.tab === String(PublicTab.Replay),
              )}
            ></btrix-sd-site-download>
          </nav>

          ${when(collection.crawlCount, () =>
            panel(PublicTab.Replay, this.renderReplay(collection)),
          )}
          ${panel(PublicTab.About, this.renderAbout(collection))}
        `,
      )}
    `;
  };

  private readonly renderError = (error?: unknown) => {
    console.log("error", error);

    return html` <div class="flex size-full items-center justify-center">
      <btrix-not-found></btrix-not-found>
    </div>`;
  };

  private readonly renderTab = (tab: PublicTab) => {
    const isSelected = tab === (this.tab as PublicTab);

    return html`
      <btrix-navigation-button
        class="part-[button]:rounded-full part-[button]:px-4"
        .active=${isSelected}
        aria-selected="${isSelected}"
        href=${`/${RouteNamespace.PublicOrgs}/${this.orgSlug}/collections/${this.collectionSlug}/${tab}`}
        @click=${this.navigate.link}
      >
        <sl-icon
          name=${this.tabLabels[tab].icon.name}
          library=${this.tabLabels[tab].icon.library}
        ></sl-icon>
        ${this.tabLabels[tab].text}</btrix-navigation-button
      >
    `;
  };

  private renderReplay(collection: PublicCollection) {
    const replaySource = new URL(
      `/api/orgs/${collection.oid}/collections/${collection.id}/public/replay.json`,
      window.location.href,
    ).href;

    return html`
      <section
        class="relative h-[--btrix-rwp-height] overflow-hidden rounded-[32px] border border-[--sd-card-line] bg-white"
      >
        <replay-web-page
          source=${replaySource}
          url=${ifDefined(collection.homeUrl || undefined)}
          ts=${ifDefined(
            collection.homeUrlTs
              ? formatRwpTimestamp(collection.homeUrlTs)
              : undefined,
          )}
          replayBase="/replay/"
          noSandbox="true"
          noCache="true"
          deepLink
          hideMetadataSidebar
          @rwp-url-change=${(e: RwpUrlChangeEvent) => {
            this.renderRoot
              .querySelector<SiteDownload>("btrix-sd-site-download")
              ?.onReplay(e.detail);
            if (!this.replayEmbed) {
              this.replayEmbed = e.currentTarget as ReplayWebPage;
              injectRwpStyles(this.replayEmbed);
            }
          }}
        ></replay-web-page>

        ${when(
          !this.replayEmbed,
          () => html`<div class="absolute inset-0">${rwpSkeleton()}</div>`,
        )}
      </section>
    `;
  }

  private renderExternalDownloads(collection: PublicCollection) {
    if (
      collection.access !== CollectionAccess.Public ||
      !collection.externalDownloads?.length
    ) {
      return nothing;
    }

    const itemsWithLinks = collection.externalDownloads.filter(
      (item) => Array.isArray(item.links) && item.links.length > 0,
    );
    if (!itemsWithLinks.length) {
      return nothing;
    }

    return html`
      <section class="mt-8">
        <btrix-section-heading>
          <h3>${msg("Downloads")}</h3>
        </btrix-section-heading>
        <div class="mt-4 space-y-4">
          ${itemsWithLinks.map(
            (item) => html`
              <div class="space-y-2">
                <h4 class="text-sm font-medium text-neutral-900">
                  ${item.name}
                </h4>
                <btrix-sd-external-links-list
                  .links=${item.links}
                ></btrix-sd-external-links-list>
              </div>
            `,
          )}
        </div>
      </section>
    `;
  }

  private renderAbout(collection: PublicCollection) {
    const metadata = metadataColumn(collection, { publicView: true });
    const downloads = this.renderExternalDownloads(collection);

    if (collection.description) {
      return html`
        <div class="flex flex-1 flex-col gap-10 lg:flex-row">
          <section
            class="w-full max-w-4xl rounded-[32px] border border-[--sd-card-line] bg-white p-5 leading-relaxed lg:p-7"
          >
            <btrix-markdown-viewer
              value=${collection.description}
            ></btrix-markdown-viewer>
            ${downloads}
          </section>
          <section class="flex-1 lg:-mt-8">
            <btrix-section-heading>
              <h3>${msg("Details")}</h3>
            </btrix-section-heading>
            <div class="mt-5">${metadata}</div>
          </section>
        </div>
      `;
    }

    return html`
      <div
        class="rounded-[32px] border border-[--sd-card-line] bg-white p-5 lg:p-7"
      >
        ${metadata} ${downloads}
      </div>
    `;
  }

  private async fetchCollection({
    orgSlug,
    collectionSlug,
  }: {
    orgSlug: string;
    collectionSlug: string;
  }): Promise<PublicCollection> {
    const resp = await fetch(
      `/api/public/orgs/${orgSlug}/collections/${collectionSlug}`,
      {
        headers: { "Content-Type": "application/json" },
      },
    );

    switch (resp.status) {
      case 200:
        return (await resp.json()) as PublicCollection;
      default:
        throw resp.status;
    }
  }
}
