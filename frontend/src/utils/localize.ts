import "@formatjs/intl-durationformat/polyfill.js";

import { configureLocalization } from "@lit/localize";
import uniq from "lodash/uniq";

import { pickLanguage } from "./pick-language";
import { cached } from "./weakCache";

import { sourceLocale, targetLocales } from "@/__generated__/locale-codes";
import {
  languageCodeSchema,
  translatedLocales,
  type AllLanguageCodes,
  type LanguageCode,
} from "@/types/localization";
import appState from "@/utils/state";

// One file per language, so that visitors download only their own
const loadLocale = async (locale: string) =>
  import(
    /* webpackChunkName: "locale-[request]" */ `/src/__generated__/locales/${locale}.ts`
  );

const { getLocale, setLocale } = configureLocalization({
  sourceLocale,
  targetLocales,
  loadLocale,
});

const defaultDateOptions: Intl.DateTimeFormatOptions = {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
};

const defaultDurationOptions: Intl.DurationFormatOptions = {
  style: "narrow",
};

/**
 * Merge app language, app settings, and navigator language into a single list of languages.
 * @param targetLang The app language
 * @param useNavigatorLocales Use navigator languages not matching app target language
 * @param navigatorLocales List of requested languages (from `navigator.languages`)
 * @returns List of locales for formatting quantities (e.g. dates, numbers, bytes, etc)
 */
export function mergeLocales(
  targetLang: LanguageCode,
  useNavigatorLocales: boolean,
  navigatorLocales: readonly string[],
) {
  if (useNavigatorLocales) {
    return uniq([...navigatorLocales, targetLang]);
  }
  return uniq([
    ...navigatorLocales.filter(
      (lang) => new Intl.Locale(lang).language === targetLang,
    ),
    targetLang,
  ]);
}

/**
 * Cached number formatter, with smart defaults.
 *
 * Uses {@linkcode cached} to keep a smart auto-filling and self-clearing cache,
 * keyed by app language, user language preferences (from app settings and from
 * navigator), and formatter options.
 */
const numberFormatter = cached(
  (
    lang: LanguageCode,
    useNavigatorLocales: boolean,
    navigatorLocales: readonly string[],
    options?: Intl.NumberFormatOptions,
  ) =>
    new Intl.NumberFormat(
      mergeLocales(lang, useNavigatorLocales, navigatorLocales),
      options,
    ),
  { cacheConstructor: Map },
);

/**
 * Cached date/time formatter, with smart defaults.
 *
 * Uses {@linkcode cached} to keep a smart auto-filling and self-clearing cache,
 * keyed by app language, user language preferences (from app settings and from
 * navigator), and formatter options.
 */
const dateFormatter = cached(
  (
    lang: LanguageCode,
    useNavigatorLocales: boolean,
    navigatorLocales: readonly string[],
    options: Intl.DateTimeFormatOptions = defaultDateOptions,
  ) =>
    new Intl.DateTimeFormat(
      mergeLocales(lang, useNavigatorLocales, navigatorLocales),
      options,
    ),
  { cacheConstructor: Map },
);

/**
 * Cached duration formatter, with smart defaults.
 *
 * Uses {@linkcode cached} to keep a smart auto-filling and self-clearing cache,
 * keyed by app language, user language preferences (from app settings and from
 * navigator), and formatter options.
 */
const durationFormatter = cached(
  (
    lang: LanguageCode,
    useNavigatorLocales: boolean,
    navigatorLocales: readonly string[],
    options: Intl.DurationFormatOptions = defaultDurationOptions,
  ) =>
    new Intl.DurationFormat(
      mergeLocales(lang, useNavigatorLocales, navigatorLocales),
      options,
    ),
  { cacheConstructor: Map },
);

const pluralFormatter = cached(
  (
    lang: LanguageCode,
    useNavigatorLocales: boolean,
    navigatorLocales: readonly string[],
    options: Intl.PluralRulesOptions,
  ) =>
    new Intl.PluralRules(
      mergeLocales(lang, useNavigatorLocales, navigatorLocales),
      options,
    ),
  { cacheConstructor: Map },
);

const listFormatter = cached(
  (
    lang: LanguageCode,
    useNavigatorLocales: boolean,
    navigatorLocales: readonly string[],
    options: Intl.ListFormatOptions,
  ) =>
    new Intl.ListFormat(
      mergeLocales(lang, useNavigatorLocales, navigatorLocales),
      options,
    ),
  { cacheConstructor: Map },
);

/** cronstrue has its own names for some locales */
export const cronLocale = (lang: LanguageCode) =>
  ({ "zh-Hans": "zh_CN", pt: "pt_BR" })[lang as string] ?? lang;

export class Localize {
  get activeLanguage() {
    // Use html `lang` as the source of truth since that's
    // the attribute watched by Shoelace
    const locale = new Intl.Locale(document.documentElement.lang);
    const withScript = locale.script
      ? `${locale.language}-${locale.script}`
      : "";
    if (
      withScript &&
      (translatedLocales as readonly string[]).includes(withScript)
    ) {
      return withScript as LanguageCode;
    }
    return locale.language as LanguageCode;
  }
  private set activeLanguage(lang: LanguageCode) {
    // Setting the `lang` attribute will automatically localize
    // all Shoelace elements and `BtrixElement`s
    document.documentElement.lang = mergeLocales(
      lang,
      false,
      navigator.languages,
    )[0];
  }

  get activeLocales() {
    return mergeLocales(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
    );
  }

  get languages() {
    return appState.settings?.localesEnabled ?? translatedLocales;
  }

  /** Latest language asked for, so that a slower earlier request is dropped */
  private requestedLanguage?: LanguageCode;

  constructor(initialLanguage: LanguageCode = sourceLocale) {
    void this.setLanguage(initialLanguage);
  }

  async initLanguage() {
    await this.setLanguage(getDefaultLang());
  }

  /**
   * User-initiated language setting
   */
  async setLanguage(lang: LanguageCode) {
    const { error } = languageCodeSchema.safeParse(lang);

    if (error) {
      console.error("Error setting language:", error.issues[0]);
      return;
    }

    this.activeLanguage = lang;
    await this.setTranslation(lang);
  }

  readonly number = (n: number, opts?: Intl.NumberFormatOptions) => {
    if (isNaN(n)) return "";

    const formatter = numberFormatter(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
      opts,
    );

    return formatter.format(n);
  };

  // Custom date formatter that takes missing `Z` into account
  readonly date = (
    d: Date | string | null,
    opts?: Intl.DateTimeFormatOptions,
  ) => {
    if (!d) {
      return "";
    }
    const date = new Date(d instanceof Date || d.endsWith("Z") ? d : `${d}Z`);

    const formatter = dateFormatter(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
      opts,
    );

    return formatter.format(date);
  };

  readonly duration = (
    d: Intl.DurationType,
    opts?: Intl.DurationFormatOptions,
  ) => {
    const formatter = durationFormatter(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
      opts,
    );

    return formatter.format(d);
  };

  private async setTranslation(lang: LanguageCode) {
    this.requestedLanguage = lang;

    // Start this download now. setLocale reports it if it fails.
    if ((targetLocales as readonly string[]).includes(lang)) {
      loadLocale(lang).catch(() => undefined);
    }

    // Must come first: only setLocale renders the page again
    await this.loadCronLocale(lang);

    if (
      lang === this.requestedLanguage &&
      lang !== getLocale() &&
      (translatedLocales as AllLanguageCodes).includes(lang)
    ) {
      await setLocale(lang);
    }
  }

  private async loadCronLocale(lang: LanguageCode) {
    try {
      await import(
        /* webpackChunkName: "cronstrue" */
        /* webpackMode: "lazy-once" */
        /* webpackInclude: /[\\/](de|en|es|fr|pt_BR|sv|zh_CN)\.js$/ */
        `cronstrue/locales/${cronLocale(lang)}`
      );
    } catch (err) {
      console.debug(err);
    }
  }

  readonly ordinal = (
    value: number,
    phrases: Record<Intl.LDMLPluralRule, string>,
  ) => {
    const formatter = pluralFormatter(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
      { type: "ordinal" },
    );
    const pluralRule = formatter.select(value);
    return phrases[pluralRule];
  };

  /**
   * From https://github.com/shoelace-style/shoelace/blob/v2.18.0/src/components/format-bytes/format-bytes.component.ts
   */
  readonly bytes = (
    value: number,
    options?: Intl.NumberFormatOptions,
    precision = 3,
  ) => {
    if (isNaN(value)) {
      return "";
    }

    const opts: Intl.NumberFormatOptions = {
      unit: "byte",
      unitDisplay: "short",
      ...options,
    };
    const bitPrefixes = ["", "kilo", "mega", "giga", "tera"]; // petabit isn't a supported unit
    const bytePrefixes = ["", "kilo", "mega", "giga", "tera", "peta"];
    const prefix = opts.unit === "bit" ? bitPrefixes : bytePrefixes;
    const index = Math.max(
      0,
      Math.min(Math.floor(Math.log10(value) / 3), prefix.length - 1),
    );
    const unit = prefix[index] + opts.unit;
    const valueToFormat = parseFloat(
      (value / Math.pow(1000, index)).toPrecision(precision),
    );

    return localize.number(valueToFormat, {
      style: "unit",
      unit,
      unitDisplay: opts.unitDisplay,
    });
  };

  readonly list = (values: string[], options?: Intl.ListFormatOptions) => {
    const opts: Intl.ListFormatOptions = {
      style: "long",
      type: "conjunction",
      ...options,
    };

    const formatter = listFormatter(
      localize.activeLanguage,
      appState.userPreferences?.useBrowserLanguageForFormatting ?? true,
      navigator.languages,
      opts,
    );

    return formatter.formatToParts(values);
  };
}

const localize = new Localize(sourceLocale);

export default localize;

export function getDefaultLang() {
  // Default to current user browser language
  return pickLanguage(
    appState.userPreferences?.language
      ? [appState.userPreferences.language]
      : navigator.languages,
    appState.settings?.localesEnabled ?? translatedLocales,
    sourceLocale,
  ) as LanguageCode;
}
