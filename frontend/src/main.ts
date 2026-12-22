import "./utils/polyfills";

import localize from "@/utils/localize";

/**
 * Many modules fill tables of labels while they load, so the visitor's language
 * must be ready before the app's modules run. This also keeps the page from
 * flashing English. A slow translation file must not hold up the page.
 */
async function start() {
  await Promise.race([
    localize.initLanguage(),
    new Promise<void>((resolve) => setTimeout(resolve, 4000)),
  ]).catch((err: unknown) => console.debug(err));

  // Same bundle, but its modules run only now.
  await import(/* webpackMode: "eager" */ "@/index");
}

void start();
