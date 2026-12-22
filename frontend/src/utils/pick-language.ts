import { match } from "@formatjs/intl-localematcher";

/**
 * The first requested language that we have, in the visitor's own order.
 *
 * `navigator.languages` holds the same list as the `Accept-Language` header.
 * Matching the whole list at once would let an exact match further down win,
 * e.g. English for a browser set to `zh-HK, en`.
 */
export function pickLanguage(
  requested: readonly string[],
  available: readonly string[],
  fallback: string,
): string {
  for (const lang of requested) {
    const found = match([lang], available, "");
    if (found) return found;
  }
  return fallback;
}
