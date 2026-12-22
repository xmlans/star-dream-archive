// Runs only inside the cached Browsertrix image with --network none.
// stdin: { archives: [base64], page: "http://...", ts: "14 digits", title, images }
// Opens the page in ReplayWeb.page and waits until every image has loaded.
const http = require("node:http");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { json } = require("node:stream/consumers");
const { setTimeout: delay } = require("node:timers/promises");
const puppeteer = require("/app/node_modules/puppeteer-core");

const origin = "http://127.0.0.1:8113";
let input, files;

const server = http.createServer((req, res) => {
  const path = new URL(req.url, origin).pathname;
  if (path === "/replay/sw.js" || path === "/replay/ui.js") {
    res.setHeader("Content-Type", "application/javascript");
    return res.end(fs.readFileSync("/app/html/rwp/" + path.split("/").pop()));
  }
  if (path === "/replay.json") {
    res.setHeader("Content-Type", "application/json");
    return res.end(JSON.stringify({ resources: files.map((bytes, i) => ({
      name: input.names[i],
      path: `${origin}/${i}.wacz`,
      size: bytes.length,
      hash: "sha256:" + createHash("sha256").update(bytes).digest("hex"),
    })) }));
  }
  if (path === "/open") {
    res.setHeader("Content-Type", "text/html");
    return res.end(`<!doctype html><script src="/replay/ui.js"></script>
      <replay-web-page replayBase="/replay/" deepLink noCache="true"
        source="${origin}/replay.json" style="display:block;height:100vh"></replay-web-page>`);
  }
  const file = /^\/(\d+)\.wacz$/.exec(path);
  if (!file || !files[file[1]]) return res.writeHead(404).end();
  const bytes = files[file[1]];
  res.setHeader("Accept-Ranges", "bytes");
  const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range || "");
  const start = !range ? 0 : range[1] ? Number(range[1]) : Math.max(0, bytes.length - Number(range[2]));
  const end = range && range[1] && range[2] ? Math.min(bytes.length - 1, Number(range[2])) : bytes.length - 1;
  if (start > end) return res.writeHead(416).end();
  if (range) {
    res.statusCode = 206;
    res.setHeader("Content-Range", `bytes ${start}-${end}/${bytes.length}`);
  }
  res.setHeader("Content-Length", end - start + 1);
  return res.end(bytes.subarray(start, end + 1));
});

async function run() {
  input = await json(process.stdin);
  files = input.archives.map((text) => Buffer.from(text, "base64"));
  await new Promise((resolve) => server.listen(8113, "127.0.0.1", resolve));
  const browser = await puppeteer.launch({
    executablePath: "/usr/bin/chromium-browser",
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking"],
  });
  try {
    const page = await browser.newPage();
    const link = new URLSearchParams({ view: "pages", url: input.page, ts: input.ts });
    await page.goto(`${origin}/open#${link}`);
    const deadline = Date.now() + 25000;
    let seen;
    do {
      await delay(200);
      seen = await Promise.all(page.frames().map((frame) => frame.evaluate(() => ({
        title: document.title,
        images: [...document.images].map((image) => image.complete && image.naturalWidth),
      })).catch(() => ({}))));
      const shown = seen.find((frame) => frame.title === input.title);
      if (shown?.images.length === input.images && shown.images.every(Boolean)) return;
    } while (Date.now() < deadline);
    assert.fail("not replayed: " + JSON.stringify(seen).slice(0, 1200));
  } finally {
    await browser.close();
  }
}

run().catch((error) => { console.error(error); process.exitCode = 1; })
  .finally(() => server.close());
