import { localized, msg } from "@lit/localize";
import clsx from "clsx";
import { html, nothing } from "lit";
import { customElement, property } from "lit/decorators.js";

import { BtrixElement } from "@/classes/BtrixElement";
import { ROUTES } from "@/routes";
import { tw } from "@/utils/tailwind";

export type AdminTabId =
  | "admin"
  | "users"
  | "crawls"
  | "storage"
  | "scheduler"
  | "nodes"
  | "branding"
  | "media"
  | "settings";

function staticRoutePath(pattern: string): string {
  return pattern.replace(/\(\/\)$/, "");
}

@customElement("btrix-sd-admin-tabs")
@localized()
export class SdAdminTabs extends BtrixElement {
  @property({ type: String })
  active?: AdminTabId;

  private get tabs(): {
    id: AdminTabId;
    href: string;
    label: string;
    icon: string;
  }[] {
    return [
      {
        id: "admin",
        href: staticRoutePath(ROUTES.admin),
        label: msg("Organizations"),
        icon: "building-fill-gear",
      },
      {
        id: "users",
        href: staticRoutePath(ROUTES.adminUsersInvite),
        label: msg("Invite Users"),
        icon: "person-plus",
      },
      {
        id: "crawls",
        href: staticRoutePath(ROUTES.adminCrawls),
        label: msg("Active Crawls"),
        icon: "gear-wide-connected",
      },
      {
        id: "storage",
        href: staticRoutePath(ROUTES.adminStorage),
        label: msg("Storage"),
        icon: "hdd-stack",
      },
      {
        id: "scheduler",
        href: staticRoutePath(ROUTES.adminScheduler),
        label: msg("Task Scheduler"),
        icon: "list-task",
      },
      {
        id: "nodes",
        href: staticRoutePath(ROUTES.adminNodes),
        label: msg("Crawler Nodes"),
        icon: "pc-display-horizontal",
      },
      {
        id: "branding",
        href: staticRoutePath(ROUTES.adminBranding),
        label: msg("Branding"),
        icon: "palette",
      },
      {
        id: "media",
        href: staticRoutePath(ROUTES.adminMedia),
        label: msg("Media library"),
        icon: "bookshelf",
      },
      {
        id: "settings",
        href: staticRoutePath(ROUTES.adminSettings),
        label: msg("Settings"),
        icon: "sliders",
      },
    ];
  }

  private isTabActive(id: AdminTabId, href: string): boolean {
    if (this.active) {
      return this.active === id;
    }
    const pathname = window.location.pathname.replace(/\/$/, "") || "/";
    if (id === "admin") {
      return pathname === "/admin";
    }
    if (id === "users") {
      return pathname.startsWith("/admin/users");
    }
    return pathname === href || pathname.startsWith(`${href}/`);
  }

  render() {
    return html`
      <nav
        aria-label=${msg("Admin Navigation")}
        class="border-b border-neutral-200 bg-white"
      >
        <div
          class="mx-auto box-border flex w-full max-w-screen-desktop items-center gap-1 overflow-x-auto px-3"
        >
          ${this.tabs.map((tab) => {
            const isActive = this.isTabActive(tab.id, tab.href);
            return html`
              <a
                href=${tab.href}
                aria-current=${isActive ? "page" : nothing}
                @click=${this.navigate.link}
                class=${clsx(
                  tw`inline-flex shrink-0 items-center gap-2 whitespace-nowrap border-b-2 px-3 py-3 text-sm transition-colors`,
                  isActive
                    ? tw`border-primary-600 font-medium text-primary-700`
                    : tw`border-transparent text-neutral-600 hover:border-neutral-300 hover:text-primary-600`,
                )}
              >
                <sl-icon name=${tab.icon} class="text-base"></sl-icon>
                <span>${tab.label}</span>
              </a>
            `;
          })}
        </div>
      </nav>
    `;
  }
}
