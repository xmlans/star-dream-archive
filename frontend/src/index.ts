import "./utils/polyfills";
import "./global";

import { provide } from "@lit/context";
import { localized, msg, str } from "@lit/localize";
import type { SlDialog, SlDrawer } from "@shoelace-style/shoelace";
import { html, nothing, type PropertyValues, type TemplateResult } from "lit";
import { customElement, property, query, state } from "lit/decorators.js";
import { guard } from "lit/directives/guard.js";
import { ifDefined } from "lit/directives/if-defined.js";
import { until } from "lit/directives/until.js";
import isEqual from "lodash/fp/isEqual";

import "./components";
import "./features";
import "./pages";

import {
  activeCrawlsCountContext,
  type ActiveCrawlsCountContext,
} from "./context/active-crawls-count/active-crawls-count";
import { type BtrixUpdateActiveCrawlsCount } from "./context/active-crawls-count/events";
import { NotificationsContextController } from "./context/notifications/NotificationsContextController";
import { notificationsContextKey } from "./context/notifications/types";
import { viewStateContext } from "./context/view-state";
import type { BtrixUserGuideShowEvent } from "./events/btrix-user-guide-show";
import { OrgTab, RouteNamespace } from "./routes";
import type { UserInfo, UserOrg } from "./types/user";
import { pageView, type AnalyticsTrackProps } from "./utils/analytics";
import { type ViewState } from "./utils/APIRouter";
import AuthService, {
  type AuthEventDetail,
  type LoggedInEventDetail,
  type NeedLoginEventDetail,
} from "./utils/AuthService";

import { BtrixElement } from "@/classes/BtrixElement";
import type { NavigateEventDetail } from "@/controllers/navigate";
import {
  DEFAULT_SITE_NAME,
  isValidHttpUrl,
  resolveBrandingAssetUrl,
  TELEGRAM_CHANNEL_URL,
} from "@/features/sd/branding-helpers";
import { type Auth } from "@/types/auth";
import {
  DEFAULT_SOURCE_CODE_URL,
  getAppSettings,
  getBranding,
  type BrandingSettings,
} from "@/utils/app";
import { DEFAULT_MAX_SCALE } from "@/utils/crawler";
import {
  closeEmbeddedSearch,
  navigateEmbeddedDocs,
  routeToUserGuide,
  searchEmbeddedDocs,
} from "@/utils/docs";
import router, { urlForName } from "@/utils/router";
import { AppStateService } from "@/utils/state";
import { formatAPIUser } from "@/utils/user";

import "@/components/layout/app-bar";

type DialogContent = {
  label?: TemplateResult | string;
  body?: TemplateResult | string;
  noHeader?: boolean;
};

export type APIUser = {
  id: string;
  email: string;
  name: string;
  is_verified: boolean;
  is_superuser: boolean;
  orgs: UserOrg[];
};

// Server will pass true as "1"
const numberToBoolean = (value: string | null) =>
  value === "1" || value === "true";

const DOCS_EMBED_PATH_PREFIX = "/docs-embed";

@customElement("browsertrix-app")
@localized()
export class App extends BtrixElement {
  /**
   * Browsertrix app version to display in the UI
   */
  @property({ type: String, useDefault: true })
  version = "";

  /**
   * Enable user registration UI
   */
  @property({
    type: Boolean,
    converter: numberToBoolean,
    useDefault: true,
    noAccessor: true,
  })
  registrationEnabled = false;

  /**
   * Enable user billing UI
   */
  @property({
    type: Boolean,
    converter: numberToBoolean,
    useDefault: true,
    noAccessor: true,
  })
  billingEnabled = false;

  /**
   * Base URL for user guide documentation
   */
  @property({ type: String, useDefault: true, noAccessor: true })
  docsUrl = "/docs/";

  /**
   * External URL for user sign up
   */
  @property({ type: String, useDefault: true, noAccessor: true })
  signUpUrl = "";

  // TODO Refactor into context
  private readonly router = router;

  authService = new AuthService();

  @provide({ context: viewStateContext })
  @state()
  private viewState!: ViewState;

  @state()
  private homeMode?: BrandingSettings["homepage"];

  @state()
  private userGuidePath = "";

  @state()
  private globalDialogContent: DialogContent = {};

  @provide({ context: activeCrawlsCountContext })
  private activeCrawlsCount?: ActiveCrawlsCountContext;

  @query("#globalDialog")
  private readonly globalDialog!: SlDialog;

  @query("#userGuideDrawer")
  private readonly userGuideDrawer!: SlDrawer;

  get orgSlugInPath() {
    return this.viewState.params.slug || "";
  }

  private readonly [notificationsContextKey] =
    new NotificationsContextController(this);

  private get homePath() {
    let path = "/log-in";
    if (this.authState) {
      if (this.userInfo?.isSuperAdmin) {
        path = `/${RouteNamespace.Superadmin}`;
      } else if (this.appState.orgSlug) {
        path = `${this.navigate.orgBasePath}/${OrgTab.Dashboard}`;
      } else if (this.userInfo?.orgs[0]) {
        path = `/${RouteNamespace.PrivateOrgs}/${this.userInfo.orgs[0].slug}/${OrgTab.Dashboard}`;
      } else {
        path = "/account/settings";
      }
    }
    return path;
  }

  get isUserInCurrentOrg(): boolean {
    const slug = this.orgSlugInPath;
    if (!this.userInfo || !slug) return false;
    return Boolean(this.userInfo.orgs.some((org) => org.slug === slug));
  }

  // The guide is large and contacts other sites, so it loads when first opened
  private userGuideLoaded = false;

  #prevVisibilityState?: DocumentVisibilityState;
  private lastAppliedBranding: BrandingSettings | null = null;

  constructor() {
    super();

    document.addEventListener("visibilitychange", () => {
      if (
        this.authState &&
        this.#prevVisibilityState &&
        document.visibilityState === "visible"
      ) {
        // Reset to current org if a new org was selected in a different tab
        this.updateOrgSlugIfNeeded();
      }

      this.#prevVisibilityState = document.visibilityState;
    });

    this.addEventListener("btrix-navigate", this.onNavigateTo);
    this.addEventListener("btrix-need-login", this.onNeedLogin);
    this.addEventListener("btrix-logged-in", this.onLoggedIn);
    this.addEventListener("btrix-log-out", this.onLogOut);
    this.attachUserGuideListeners();
  }

  async connectedCallback() {
    let authState: AuthService["authState"] = null;
    try {
      authState = await AuthService.initSessionStorage();
    } catch (e) {
      console.debug(e);
    }
    this.syncViewState();
    if (this.viewState.route) {
      this.userGuidePath = routeToUserGuide[this.viewState.route] ?? "";
    }

    if (authState) {
      this.authService.saveLogin(authState);
    }
    if (authState && !this.userInfo) {
      void this.fetchAndUpdateUserInfo();
    }

    super.connectedCallback();

    AppStateService.updateEnv({
      version: this.version,
      registrationEnabled: this.registrationEnabled,
      billingEnabled: this.billingEnabled,
      docsUrl: this.docsUrl,
      signUpUrl: this.signUpUrl,
    });
    void getAppSettings();
    void getBranding().then(({ homepage }) => {
      this.homeMode = homepage;
      if (this.viewState.route === "home" && homepage === "login") {
        this.routeTo(this.homePath);
      }
    });

    window.addEventListener("popstate", () => {
      this.syncViewState();
    });

    this.startSyncBrowserTabs();
  }

  private attachUserGuideListeners() {
    this.addEventListener(
      "btrix-user-guide-show",
      (e: BtrixUserGuideShowEvent) => {
        e.stopPropagation();
        void this.showUserGuide(e.detail);
      },
    );
  }

  firstUpdated() {
    this.trackPageView();
  }

  willUpdate(changedProperties: Map<string, unknown>) {
    if (changedProperties.has("viewState")) {
      this.handleViewStateChange(
        changedProperties.get("viewState") as undefined | ViewState,
      );
    }
  }

  protected updated(changedProperties: PropertyValues): void {
    if (this.appState.branding !== this.lastAppliedBranding) {
      this.syncBrandingDom(this.appState.branding);
      this.lastAppliedBranding = this.appState.branding;
    }

    if (
      changedProperties.has("userGuidePath") &&
      changedProperties.get("userGuidePath") !== undefined
    ) {
      const iframe = this.userGuideDrawer.querySelector("iframe");

      if (iframe) {
        const docsPath = `${DOCS_EMBED_PATH_PREFIX}/user-guide${this.userGuidePath ? `/${this.userGuidePath}` : ""}`;

        navigateEmbeddedDocs(iframe, docsPath);
      } else {
        console.debug("user guide iframe not found");
      }
    }
  }

  private syncBrandingDom(branding: BrandingSettings | null) {
    const fontStyleId = "sd-display-font";
    const existingFontStyle = document.getElementById(fontStyleId);
    const fontUrl = resolveBrandingAssetUrl(branding, "displayFont");

    if (fontUrl) {
      const safeFontUrl = fontUrl.replace(/["\\\n\r]/g, "");
      const cssText = `@font-face { font-family: "SD Display"; src: url("${safeFontUrl}"); font-display: swap; } :root { --sd-font-display: "SD Display"; }`;
      if (existingFontStyle) {
        if (existingFontStyle.textContent !== cssText) {
          existingFontStyle.textContent = cssText;
        }
      } else {
        const style = document.createElement("style");
        style.id = fontStyleId;
        style.textContent = cssText;
        document.head.appendChild(style);
      }
    } else if (existingFontStyle) {
      existingFontStyle.remove();
    }

    const faviconUrl = resolveBrandingAssetUrl(branding, "favicon");
    if (faviconUrl) {
      const icons = Array.from(
        document.querySelectorAll<HTMLLinkElement>('link[rel="icon"]'),
      );
      const primary = icons[0] ?? document.createElement("link");
      primary.rel = "icon";
      if (primary.getAttribute("href") !== faviconUrl) {
        primary.setAttribute("href", faviconUrl);
        primary.removeAttribute("type");
        primary.removeAttribute("sizes");
      }
      if (!primary.isConnected) {
        document.head.appendChild(primary);
      }
      for (const extra of icons.slice(1)) {
        extra.remove();
      }
    }

    if (
      branding?.siteName &&
      (!document.title ||
        document.title === DEFAULT_SITE_NAME ||
        document.title === "Browsertrix")
    ) {
      document.title = branding.siteName;
    }
  }

  private handleViewStateChange(prevValue?: ViewState) {
    switch (this.viewState.route) {
      case "orgs":
        // Orgs index page don't exist right now
        this.routeTo(this.navigate.orgBasePath);
        break;
      case "publicOrgs":
        // Public index page don't exist right now
        this.routeTo("/");
        break;
      case "org": {
        if (prevValue) {
          this.updateOrgSlugIfNeeded();
        }
        break;
      }
      case "home":
        if (this.homeMode === "login") {
          this.routeTo(this.homePath);
        }
        break;
      default:
        break;
    }
  }

  getLocationPathname() {
    return window.location.pathname;
  }

  private syncViewState() {
    const pathname = this.getLocationPathname();

    if (
      this.authService.authState &&
      (pathname === "/log-in" || pathname === "/reset-password")
    ) {
      // Redirect to logged in home page
      this.viewState = this.router.match(this.navigate.orgBasePath);
      window.history.replaceState(this.viewState, "", this.viewState.pathname);
    } else {
      const nextViewState = this.router.match(
        `${pathname}${window.location.search}`,
      );
      if (
        !(this.viewState as unknown) ||
        this.viewState.pathname !== nextViewState.pathname ||
        !isEqual(this.viewState.params, nextViewState.params)
      ) {
        this.viewState = nextViewState;
        this.updateOrgSlugIfNeeded();
      }
    }
  }

  private updateOrgSlugIfNeeded() {
    const slug = this.viewState.params.slug || null;
    if (
      this.isUserInCurrentOrg &&
      this.viewState.route === "org" &&
      slug !== this.appState.orgSlug
    ) {
      AppStateService.updateOrgSlug(slug);
    }
  }

  private async fetchAndUpdateUserInfo(e?: CustomEvent) {
    if (e) {
      e.stopPropagation();
    }
    try {
      const user = await this.getUserInfo();

      AppStateService.updateUser(formatAPIUser(user));
    } catch (err) {
      if ((err as Error | null | undefined)?.message === "Unauthorized") {
        console.debug(
          "Unauthorized with authState:",
          this.authService.authState,
        );
        this.clearUser();
        this.routeTo(urlForName("login"));
      }
    }
  }

  routeTo(
    newViewPath: string,
    state?: { [key: string]: unknown },
    replace?: boolean,
  ) {
    let url;

    if (newViewPath.startsWith("http")) {
      url = new URL(newViewPath);
    } else {
      url = new URL(
        `${window.location.origin}/${newViewPath.replace(/^\//, "")}`,
      );
    }

    // Remove hash from path for matching
    newViewPath = `${url.pathname}${url.search}`;

    if (newViewPath === "/log-in" && this.authService.authState) {
      // Redirect to logged in home page
      this.viewState = this.router.match(this.navigate.orgBasePath);
    } else {
      this.viewState = this.router.match(newViewPath);
    }

    this.viewState.data = state;
    const urlStr = `${this.viewState.pathname.replace(url.search, "")}${url.hash}${
      url.search
    }`;

    if (replace) {
      window.history.replaceState(this.viewState, "", urlStr);
    } else {
      window.history.pushState(this.viewState, "", urlStr);
    }

    this.trackPageView();
  }

  trackPageView() {
    const { slug, collectionSlug } = this.viewState.params;
    const pageViewProps: AnalyticsTrackProps = {
      org_slug: slug || null,
      logged_in: !!this.authState,
    };

    if (collectionSlug) {
      pageViewProps.collection_slug = collectionSlug;
    }

    pageView(pageViewProps);
  }

  render() {
    return html`
      <div class="min-w-screen relative flex min-h-screen flex-col">
        ${this.renderSuperadminBanner()}
        <btrix-app-bar
          .viewState=${this.viewState}
          .orgSlugInPath=${this.orgSlugInPath}
          @btrix-update-active-crawls-count=${this.onUpdateActiveCrawlsCount}
        ></btrix-app-bar>
        ${this.renderAlertBanner()}
        <main
          class="relative flex flex-auto transition-[padding] md:min-h-[calc(100vh-3.125rem)]"
        >
          ${this.renderPage()}
        </main>
        <div class="border-t border-neutral-200 bg-white">
          ${this.renderFooter()}
        </div>

        ${this.renderUserGuide()}
      </div>

      <sl-dialog
        id="globalDialog"
        ?noHeader=${this.globalDialogContent.noHeader === true}
        label=${this.globalDialogContent.label || msg("Message")}
        @sl-after-hide=${() => (this.globalDialogContent = {})}
        >${this.globalDialogContent.body}</sl-dialog
      >

      <btrix-toast-stack></btrix-toast-stack>
    `;
  }

  private renderUserGuide() {
    this.userGuideLoaded ||= this.appState.userGuideOpen;

    return html`
      <sl-drawer
        id="userGuideDrawer"
        label=${msg("User Guide")}
        class="[--body-spacing:0] [--footer-spacing:var(--sl-spacing-2x-small)] [--size:--btrix-user-guide-width] part-[base]:fixed part-[base]:z-50 part-[header-actions]:px-1 part-[panel]:shadow-[0_-1px_0_1px_rgba(0,0,0,0.1)] part-[header]:[border-bottom:var(--btrix-border)]"
        ?open=${this.appState.userGuideOpen}
        contained
        @sl-hide=${() => {
          AppStateService.updateUserGuideOpen(false);
        }}
      >
        <span slot="label" class="flex items-center gap-3">
          <sl-icon name="book"></sl-icon>
          <span>${msg("User Guide")}</span>
        </span>
        ${guard(
          // Only set src the first render, then navigate using iframe directly
          [this.userGuideLoaded],
          () =>
            this.userGuideLoaded
              ? html`<iframe
                  class="size-full"
                  src="${DOCS_EMBED_PATH_PREFIX}/user-guide/${this
                    .userGuidePath}"
                ></iframe>`
              : nothing,
        )}
        <sl-icon-button
          slot="header-actions"
          name="box-arrow-up-right"
          href="${this.docsUrl}user-guide/${this.userGuidePath}"
          target="_blank"
          title=${msg("Open in New Tab")}
        ></sl-icon-button>
      </sl-drawer>
    `;
  }

  private renderSuperadminBanner() {
    if (this.userInfo?.isSuperAdmin) {
      return html`<btrix-super-admin-banner
        class="contents"
      ></btrix-super-admin-banner>`;
    }
  }

  private renderAlertBanner() {
    if (this.userInfo?.orgs && !this.userInfo.orgs.length) {
      return this.renderNoOrgsBanner();
    }
  }

  private renderNoOrgsBanner() {
    return html`
      <div class="border-b bg-slate-100 py-5">
        <div class="mx-auto box-border w-full max-w-screen-desktop px-3">
          <sl-alert variant="warning" open>
            <sl-icon slot="icon" name="exclamation-triangle-fill"></sl-icon>
            <strong class="block font-semibold">
              ${msg("Your account isn't quite set up yet")}
            </strong>
            ${msg(
              "You must belong to at least one org in order to access Browsertrix features.",
            )}
            ${this.appState.settings?.salesEmail
              ? msg(
                  str`If you haven't received an invitation to an org, please contact us at ${this.appState.settings.salesEmail}.`,
                )
              : msg(
                  str`If you haven't received an invitation to an org, please contact your Browsertrix administrator.`,
                )}
          </sl-alert>
        </div>
      </div>
    `;
  }

  private renderFooter() {
    const branding = this.appState.branding;
    const rawSourceUrl = branding?.sourceCodeUrl.trim() || "";
    const sourceCodeUrl = isValidHttpUrl(rawSourceUrl)
      ? rawSourceUrl
      : DEFAULT_SOURCE_CODE_URL;
    const footerText = branding?.footerText.trim();

    return html`
      <footer
        class="mx-auto box-border flex w-full max-w-screen-desktop flex-col items-center gap-4 p-3 md:flex-row"
      >
        <div
          class="flex flex-1 flex-wrap items-center gap-x-4 gap-y-1 text-xs text-neutral-600"
        >
          <a
            class="flex items-center gap-2 text-sm leading-none text-neutral-600 hover:text-primary"
            href=${sourceCodeUrl}
            target="_blank"
            rel="noopener noreferrer"
          >
            <sl-icon name="github" class="size-4 text-base"></sl-icon>
            ${msg("Source Code")}
          </a>
          ${footerText ? html`<span>${footerText}</span>` : nothing}
        </div>
        <a
          class="flex items-center gap-2 leading-none text-neutral-600 hover:text-primary"
          href=${TELEGRAM_CHANNEL_URL}
          target="_blank"
          rel="noopener noreferrer"
        >
          <sl-icon name="telegram" class="size-4 text-base"></sl-icon>
          ${msg("Telegram Channel")}
        </a>
        <div class="flex-1 text-xs text-neutral-600 md:text-right">
          © ${new Date().getFullYear()} Star Dream
        </div>
      </footer>
    `;
  }

  // TODO move into separate component
  private renderPage() {
    switch (this.viewState.route) {
      case "home":
        return this.homeMode === "portal"
          ? html`<btrix-sd-portal class="w-full" path="/"></btrix-sd-portal>`
          : nothing;
      case "portalCollections":
      case "portalLibrary":
      case "portalGuide":
      case "portalSearch":
        return html`<btrix-sd-portal
          class="w-full"
          .path=${this.viewState.pathname}
        ></btrix-sd-portal>`;
      case "portalReader":
        return html`<btrix-sd-reader
          mediaId=${this.viewState.params.mediaId}
        ></btrix-sd-reader>`;
      case "signUp": {
        if (this.registrationEnabled) {
          return html`<btrix-sign-up
            class="flex w-full items-center justify-center"
          ></btrix-sign-up>`;
        } else {
          return this.renderNotFoundPage();
        }
      }

      case "verify":
        return html`<btrix-verify
          class="flex w-full items-center justify-center"
          token="${this.viewState.params.token}"
          @user-info-change="${this.onUserInfoChange}"
        ></btrix-verify>`;

      case "join":
        return html`<btrix-join
          class="flex w-full items-center justify-center"
          token="${this.viewState.params.token}"
          email="${this.viewState.params.email}"
        ></btrix-join>`;

      case "acceptInvite":
        return html`<btrix-accept-invite
          class="flex w-full items-center justify-center"
          token="${this.viewState.params.token}"
          email="${this.viewState.params.email}"
        ></btrix-accept-invite>`;

      case "login":
      case "loginWithRedirect":
      case "forgotPassword":
        return html`<btrix-log-in
          class="flex w-full flex-col items-center justify-center"
          .viewState=${this.viewState}
          redirectUrl=${this.viewState.params.redirectUrl ||
          this.viewState.data?.redirectUrl}
        ></btrix-log-in>`;

      case "resetPassword":
        return html`<btrix-reset-password
          class="flex w-full items-center justify-center"
          .viewState=${this.viewState}
        ></btrix-reset-password>`;

      case "admin":
        return this.renderAdminPage(
          () => html`
            <btrix-admin
              class="w-full"
              .openNewOrgDialog=${!!this.viewState.params.newOrg}
            ></btrix-admin>
          `,
        );

      case "orgs":
        return html`<btrix-orgs class="w-full"></btrix-orgs>`;

      case "org": {
        if (!this.isUserInCurrentOrg) {
          if (this.authState && !this.userInfo) {
            // Wait for user info to finish loading
            return this.renderSpinner();
          }

          if (this.userInfo) {
            return this.renderNotFoundPage();
          }
        }

        const slug = this.viewState.params.slug;
        const orgPath = this.viewState.pathname;
        const pathname = this.getLocationPathname();
        const orgTab = pathname
          .slice(pathname.indexOf(slug) + slug.length)
          .replace(/(^\/|\/$)/, "")
          .split("/")[0]
          .split("?")[0];

        return html`<btrix-org
          class="w-full"
          .viewStateData=${this.viewState.data}
          .params=${this.viewState.params}
          .maxBrowserWindows=${this.appState.settings?.maxBrowserWindows ||
          DEFAULT_MAX_SCALE}
          orgPath=${orgPath.split(slug)[1]}
          orgTab=${orgTab}
          @btrix-update-active-crawls-count=${this.onUpdateActiveCrawlsCount}
        ></btrix-org>`;
      }

      case "publicOrg":
        return html`<btrix-public-org
          class="w-full"
          orgSlug=${this.viewState.params.slug}
        ></btrix-public-org>`;

      case "publicCollection": {
        const { collectionSlug, collectionTab } = this.viewState.params;

        if (!collectionSlug) {
          break;
        }

        return html`<btrix-collection
          class="w-full"
          orgSlug=${this.viewState.params.slug}
          collectionSlug=${collectionSlug}
          tab=${ifDefined(collectionTab || undefined)}
        ></btrix-collection>`;
      }

      case "accountSettings":
        return html`<btrix-account-settings
          class="mx-auto box-border w-full max-w-screen-desktop p-2 md:py-8"
          tab=${this.viewState.params.settingsTab}
        ></btrix-account-settings>`;

      case "adminUsers":
      case "adminUsersInvite":
        return this.renderAdminPage(
          () => html`<btrix-users-invite class="w-full"></btrix-users-invite>`,
        );

      case "adminCrawls":
      case "adminCrawl":
        return this.renderAdminPage(
          () =>
            html`<btrix-crawls
              class="w-full"
              crawlId=${this.viewState.params.crawlId}
              @btrix-update-active-crawls-count=${this
                .onUpdateActiveCrawlsCount}
            ></btrix-crawls>`,
        );

      case "adminStorage":
        return this.renderAdminPage(
          () => html`<btrix-sd-storage class="w-full"></btrix-sd-storage>`,
        );

      case "adminScheduler":
        return this.renderAdminPage(
          () => html`<btrix-sd-scheduler class="w-full"></btrix-sd-scheduler>`,
        );

      case "adminNodes":
        return this.renderAdminPage(
          () => html`<btrix-sd-nodes class="w-full"></btrix-sd-nodes>`,
        );

      case "adminBranding":
        return this.renderAdminPage(
          () => html`<btrix-sd-branding class="w-full"></btrix-sd-branding>`,
        );

      case "adminMedia":
        return this.renderAdminPage(
          () => html`<btrix-sd-media class="w-full"></btrix-sd-media>`,
        );

      case "adminSettings":
        return this.renderAdminPage(
          () => html`<btrix-sd-settings class="w-full"></btrix-sd-settings>`,
        );

      case "awpUploadRedirect": {
        const { orgId, uploadId } = this.viewState.params;
        const slug = this.userInfo?.orgs.find((org) => org.id === orgId)?.slug;
        if (slug) {
          this.routeTo(`/orgs/${slug}/items/upload/${uploadId}`);
          return;
        }
        // falls through
      }

      default:
        return this.renderNotFoundPage();
    }
  }

  private renderAdminPage(renderer: () => TemplateResult) {
    // if (!this.userInfo) return this.renderSpinner();

    if (this.userInfo?.isSuperAdmin) {
      // Dynamically import admin pages
      return until(
        import(/* webpackChunkName: "admin" */ "@/pages/admin/index").then(
          renderer,
        ),
      );
    }

    return this.renderNotFoundPage();
  }

  private renderSpinner() {
    return html`
      <div class="flex w-full items-center justify-center text-3xl">
        <sl-spinner></sl-spinner>
      </div>
    `;
  }

  private renderNotFoundPage() {
    return html`<btrix-not-found
      class="flex w-full items-center justify-center"
    ></btrix-not-found>`;
  }

  private async showUserGuide({
    path = "",
    search,
  }: BtrixUserGuideShowEvent["detail"]) {
    const iframe = this.userGuideDrawer.querySelector("iframe");

    if (search) {
      if (iframe) {
        searchEmbeddedDocs(iframe);
      } else {
        AppStateService.updateUserGuideOpen(true);
        await this.updateComplete;

        const added = this.userGuideDrawer.querySelector("iframe");
        added?.addEventListener("load", () => searchEmbeddedDocs(added), {
          once: true,
        });
      }
    } else {
      this.userGuidePath = path;

      await this.updateComplete;

      // FIXME If the search button is manually clicked, the modal will re-open
      // after navigation. Setting a timeout seems to prevent this from happening.
      window.setTimeout(() => {
        if (iframe) {
          closeEmbeddedSearch(iframe);
        } else {
          console.debug("no embedded docs iframe");
        }
      }, 150);
    }

    if (!this.appState.userGuideOpen) {
      AppStateService.updateUserGuideOpen(true);
    }
  }

  private readonly onUpdateActiveCrawlsCount = (
    e: BtrixUpdateActiveCrawlsCount,
  ) => {
    e.stopPropagation();

    this.activeCrawlsCount = {
      ...this.activeCrawlsCount,
      ...e.detail,
    };
  };

  onLogOut(event: CustomEvent<{ redirect?: boolean } | null>) {
    const detail = event.detail || {};
    const redirect = detail.redirect !== false;

    this.clearUser();

    if (redirect) {
      this.routeTo(urlForName("login"));
    }
  }

  onLoggedIn(event: CustomEvent<LoggedInEventDetail>) {
    const { detail } = event;

    this.authService.saveLogin({
      username: detail.username,
      headers: detail.headers,
      tokenExpiresAt: detail.tokenExpiresAt,
    });

    if (!detail.api) {
      this.routeTo(detail.redirectUrl || this.homePath);
    }

    if (detail.firstLogin) {
      this.onFirstLogin({ email: detail.username });
    }

    if (!this.userInfo) {
      if (detail.user) {
        AppStateService.updateUser(formatAPIUser(detail.user));
      } else {
        void this.fetchAndUpdateUserInfo();
      }
    }
  }

  onNeedLogin = (e: CustomEvent<NeedLoginEventDetail>) => {
    e.stopPropagation();

    this.clearUser();
    const redirectUrl = e.detail.redirectUrl;
    this.routeTo(urlForName("login"), {
      redirectUrl,
    });
    if (redirectUrl && redirectUrl !== "/") {
      this.notify.toast({
        message: msg("Please log in to continue."),
        variant: "warning",
        icon: "exclamation-triangle",
        id: "log-in",
      });
    }
  };

  onNavigateTo = (event: CustomEvent<NavigateEventDetail>) => {
    event.stopPropagation();

    const { url, state, resetScroll, replace } = event.detail;

    this.routeTo(url, state, replace);

    if (resetScroll) {
      // Scroll to top of page
      window.scrollTo({ top: 0 });
    }
  };

  onUserInfoChange(event: CustomEvent<Partial<UserInfo>>) {
    AppStateService.updateUser({
      ...this.userInfo,
      ...event.detail,
    } as UserInfo);
  }

  async getUserInfo(): Promise<APIUser> {
    return this.api.fetch("/users/me");
  }

  private clearUser() {
    this.authService.logout();
    this.authService = new AuthService();
    AppStateService.resetUser();
  }

  private showDialog(content: DialogContent) {
    this.globalDialogContent = content;
    void this.globalDialog.show();
  }

  private closeDialog() {
    void this.globalDialog.hide();
  }

  private onFirstLogin({ email }: { email: string }) {
    this.showDialog({
      label: "Welcome to Browsertrix",
      noHeader: true,
      body: html`
        <div class="grid gap-4 text-center">
          <p class="mt-8 text-xl font-medium">
            ${msg("Welcome to Browsertrix!")}
          </p>

          <p>
            ${msg(
              html`A confirmation email was sent to: <br />
                <strong>${email}</strong>.`,
            )}
          </p>
          <p class="mx-auto max-w-xs">
            ${msg(
              "Click the link in your email to confirm your email address.",
            )}
          </p>
        </div>

        <div class="mb-4 mt-8 text-center">
          <sl-button variant="primary" @click=${() => this.closeDialog()}
            >${msg("Got it, go to dashboard")}</sl-button
          >
        </div>
      `,
    });
  }

  private startSyncBrowserTabs() {
    AuthService.broadcastChannel.addEventListener(
      "message",
      ({ data }: { data: AuthEventDetail }) => {
        if (data.name === "auth_storage") {
          if (data.value !== AuthService.storage.getItem()) {
            if (data.value) {
              this.authService.saveLogin(JSON.parse(data.value) as Auth);
              void this.fetchAndUpdateUserInfo();
              this.syncViewState();
            } else {
              this.clearUser();
              this.routeTo(urlForName("login"));
            }
          }
        }
      },
    );
  }
}
