import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildLibraryHref,
  buildLibrarySearchApiUrl,
  buildLibrarySearchHref,
  buildMediaApiUrl,
  buildPortalPageHref,
  buildPublicCapturesApiUrl,
  buildPublicCollectionsApiUrl,
  buildPublicSearchHref,
  buildReplayUrl,
  classifySearchQuery,
  formatArchiveBytes,
  groupCapturesByYearMonth,
  mediaServiceHref,
  parseCaptureTimestamp,
  parseCollectionsPageParams,
  parseLibraryParams,
  parseSearchPageParams,
} from "../src/features/sd/portal-helpers.ts";

test("media searches preserve titles, selected catalog and paging", () => {
  const query = parseLibraryParams("?kind=audiobook&q=+A%26B+星梦+&page=3");
  assert.deepEqual(query, {kind:"audiobook", q:"A&B 星梦", page:3});
  const href = buildLibraryHref(query);
  assert.equal(href, "/library?kind=audiobook&q=A%26B+%E6%98%9F%E6%A2%A6&page=3");
  assert.equal(buildMediaApiUrl(query), href.replace("/library", "/api/sd/public/media"));
  assert.equal(buildLibraryHref({kind:"ebook",q:"example.org"}), "/library?kind=ebook&q=example.org");
  assert.equal(buildMediaApiUrl(parseLibraryParams("?kind=bad&page=0")), "/api/sd/public/media?kind=ebook&page=1");
});

test("library service links allow secure absolute URLs or same-origin paths", () => {
  assert.equal(mediaServiceHref("https://books.example.org"), "https://books.example.org/");
  assert.equal(mediaServiceHref("/listen/"), "/listen/");
  for (const value of [null,"file:///a","ftp://x","http://x","//x","/\\x","/\nx","https://user:pass@x","javascript:void(0)"]) {
    assert.equal(mediaServiceHref(value),null);
  }
});

test("public archive size uses decimal units and preserves zero", () => {
  assert.equal(formatArchiveBytes(0, "en"), "0 B");
  assert.equal(formatArchiveBytes(999, "en"), "999 B");
  assert.equal(formatArchiveBytes(1000, "en"), "1 KB");
  assert.equal(formatArchiveBytes(1234567890123, "en"), "1.23 TB");
});

test("search classifies hostnames while keeping keywords and invalid schemes out of URLs", () => {
  assert.equal(buildPublicSearchHref("example.org/a"), "/search?url=https%3A%2F%2Fexample.org%2Fa");
  assert.equal(buildPublicSearchHref(" Archive title "), "/search?q=Archive+title");
  assert.equal(buildPublicSearchHref("javascript:alert(1)"), "/search?q=javascript%3Aalert%281%29");
});

test("capture paging retains query order, prefix and year", () => {
  const url = "https://site.test/中文?z=1&b=2";
  const href = buildPortalPageHref({url, prefix: true, year: 2024, page: 3});
  const params = parseSearchPageParams(href.slice(href.indexOf("?")));
  assert.deepEqual(params, {mode: "url", url, prefix: true, year: 2024, page: 3, q: ""});
  const query = new URL(buildPublicCapturesApiUrl(params), "https://archive.test").searchParams;
  assert.deepEqual(Object.fromEntries(query), {url, prefix: "1", year: "2024", page: "3"});
});

test("directory query and filters survive page navigation", () => {
  const params = parseCollectionsPageParams("?sort=name&org=demo&q=hello+world&page=2");
  assert.equal(buildPortalPageHref(params), "/collections?q=hello+world&org=demo&sort=name&page=2");
  assert.equal(buildPublicCollectionsApiUrl(params), "/api/sd/public/collections?q=hello+world&org=demo&sort=name&page=2");
});

test("calendar and replay deep links use UTC even across New Year", () => {
  const ts = "2025-01-01T00:15:00+01:00";
  const result = groupCapturesByYearMonth([{ts}, {ts:"bad"}, {ts:"20250201003000"}]);
  assert.deepEqual(result.map(y => [y.year,y.months[0].month,y.count]), [[2025,2,1],[2024,12,1]]);
  const link = buildReplayUrl("org", "news", "https://example.org/a?x=1&y=2", ts);
  assert.equal(link, "/explore/org/collections/news/replay#url=https%3A%2F%2Fexample.org%2Fa%3Fx%3D1%26y%3D2&ts=20241231231500");
});

test("search classifies host:port with query or fragment as URL while rejecting schemes", () => {
  assert.deepEqual(classifySearchQuery("example.org:8080?x=1"), {
    kind: "url",
    query: "https://example.org:8080?x=1",
  });
  assert.deepEqual(classifySearchQuery("example.org:8080#section"), {
    kind: "url",
    query: "https://example.org:8080#section",
  });
  assert.deepEqual(classifySearchQuery("sub.site.org:8443/p?a=1#b"), {
    kind: "url",
    query: "https://sub.site.org:8443/p?a=1#b",
  });
  assert.equal(buildPublicSearchHref("example.org:8080?x=1"), "/search?url=https%3A%2F%2Fexample.org%3A8080%3Fx%3D1");
  assert.deepEqual(classifySearchQuery("mailto:user@example.com"), {
    kind: "keyword",
    query: "mailto:user@example.com",
  });
});

test("parseCaptureTimestamp rejects compact time rollovers and treats naive ISO strings as UTC", () => {
  for (const invalid of [
    "20240229126599",
    "20240229240000",
    "20240229120060",
    "20240229126000",
    "20230229120000",
    "2023-02-29T12:00:00Z",
    "2024-02-30T00:00:00+01:00",
    "2024-04-30T24:00:00",
    "not a timestamp 2024",
  ]) {
    assert.equal(parseCaptureTimestamp(invalid), null);
    assert.ok(
      !buildReplayUrl("org", "books", "https://example.org/", invalid).includes("&ts="),
    );
  }

  assert.deepEqual(parseCaptureTimestamp("20240229125959"), {
    year: 2024,
    month: 2,
    day: 29,
    ms: Date.UTC(2024, 1, 29, 12, 59, 59),
    rwpTs: "20240229125959",
  });

  assert.deepEqual(parseCaptureTimestamp("2025-01-01T00:15:00"), {
    year: 2025,
    month: 1,
    day: 1,
    ms: Date.UTC(2025, 0, 1, 0, 15, 0),
    rwpTs: "20250101001500",
  });

  assert.deepEqual(parseCaptureTimestamp("2025-01-01T00:15:00.500"), {
    year: 2025,
    month: 1,
    day: 1,
    ms: Date.UTC(2025, 0, 1, 0, 15, 0, 500),
    rwpTs: "20250101001500",
  });

  assert.deepEqual(parseCaptureTimestamp("2025-01-01 00:15:00"), {
    year: 2025,
    month: 1,
    day: 1,
    ms: Date.UTC(2025, 0, 1, 0, 15, 0),
    rwpTs: "20250101001500",
  });

  assert.deepEqual(parseCaptureTimestamp("2025-01-01T00:15:00+01:00"), {
    year: 2024,
    month: 12,
    day: 31,
    ms: Date.UTC(2024, 11, 31, 23, 15, 0),
    rwpTs: "20241231231500",
  });
});

test("cross-library search URLs and scope=all query parsing preserve exact param shape", () => {
  assert.equal(
    buildLibrarySearchHref(" 星梦 archive "),
    "/search?scope=all&q=%E6%98%9F%E6%A2%A6+archive",
  );
  assert.equal(buildLibrarySearchHref("   "), "/search?scope=all");
  assert.equal(
    buildLibrarySearchApiUrl(" 星梦 archive "),
    "/api/sd/public/library-search?q=%E6%98%9F%E6%A2%A6+archive",
  );
  assert.equal(
    buildLibrarySearchApiUrl("星梦", 25),
    "/api/sd/public/library-search?q=%E6%98%9F%E6%A2%A6&limit=25",
  );
  assert.equal(
    buildLibrarySearchApiUrl("星梦", 0),
    "/api/sd/public/library-search?q=%E6%98%9F%E6%A2%A6",
  );

  assert.deepEqual(parseSearchPageParams("?scope=all&q=+hello+world+&page=2"), {
    mode: "all",
    url: "",
    prefix: false,
    year: null,
    q: "hello world",
    page: 2,
  });
  assert.deepEqual(parseSearchPageParams("?q=hello+world"), {
    mode: "keyword",
    url: "",
    prefix: false,
    year: null,
    q: "hello world",
    page: 1,
  });
  assert.deepEqual(parseSearchPageParams("?scope=web&q=hello"), {
    mode: "keyword",
    url: "",
    prefix: false,
    year: null,
    q: "hello",
    page: 1,
  });
  assert.deepEqual(parseSearchPageParams("?scope=all"), {
    mode: "idle",
    url: "",
    prefix: false,
    year: null,
    q: "",
    page: 1,
  });
  assert.deepEqual(
    parseSearchPageParams("?scope=all&url=https%3A%2F%2Fexample.org&prefix=1&year=2024"),
    {
      mode: "url",
      url: "https://example.org",
      prefix: true,
      year: 2024,
      q: "",
      page: 1,
    },
  );
});
