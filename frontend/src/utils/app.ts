import appState, { AppStateService } from "./state";

import {
  DEFAULT_SITE_NAME,
  type BrandingSettingsOut,
} from "@/features/sd/branding-helpers";
import { translatedLocales } from "@/types/localization";

export type SdFeatures = {
  deployMode: "k8s" | "docker";
  k8sExecutor: boolean;
  profileBrowser: boolean;
  qa: boolean;
  dedupe: boolean;
  crawlerProxies: boolean;
  liveWatch: boolean;
};

export type AppSettings = {
  defaultBehaviorTimeSeconds: number;
  defaultPageLoadTimeSeconds: number;
  maxPagesPerCrawl: number;
  numBrowsersPerInstance: number;
  maxBrowserWindows: number;
  salesEmail: string;
  supportEmail: string;
  localesEnabled?: readonly string[];
  pausedExpiryMinutes?: number;
  rateLimitDurationMinutes?: number;
  sdFeatures?: SdFeatures;
};

const fallbackSettings = {
  defaultBehaviorTimeSeconds: 0,
  defaultPageLoadTimeSeconds: 0,
  maxPagesPerCrawl: 0,
  numBrowsersPerInstance: 1,
  maxBrowserWindows: 4,
  salesEmail: "",
  supportEmail: "",
  localesEnabled: translatedLocales,
} satisfies AppSettings;

export async function getAppSettings(): Promise<AppSettings> {
  if (appState.settings) {
    return appState.settings;
  }

  let data: AppSettings = fallbackSettings;

  try {
    const resp = await fetch("/api/settings", {
      headers: { "Content-Type": "application/json" },
    });

    if (resp.status === 200) {
      data = (await resp.json()) as AppSettings;

      AppStateService.updateSettings(data);
    } else {
      console.debug(resp);
    }
  } catch (err) {
    console.error(err);
  }

  return data;
}

export type BrandingSettings = BrandingSettingsOut;

export const DEFAULT_SOURCE_CODE_URL =
  "https://github.com/xmlans/star-dream-archive";

const fallbackBranding: BrandingSettings = {
  siteName: DEFAULT_SITE_NAME,
  titleTemplate: "{page} – {siteName}",
  description: "",
  homepage: "login",
  portalIntro: "",
  footerText: "",
  sourceCodeUrl: DEFAULT_SOURCE_CODE_URL,
  portalFeaturedCollections: [],
  faviconHash: null,
  logoHash: null,
  logoDarkHash: null,
  displayFontHash: null,
};

export async function getBranding(force = false): Promise<BrandingSettings> {
  if (!force && appState.branding) {
    return appState.branding;
  }

  let data: BrandingSettings = fallbackBranding;

  try {
    const resp = await fetch("/api/sd/branding", {
      headers: { "Content-Type": "application/json" },
    });

    if (resp.status === 200) {
      data = (await resp.json()) as BrandingSettings;

      AppStateService.updateBranding(data);
    } else {
      console.debug(resp);
    }
  } catch (err) {
    console.error(err);
  }

  return data;
}
