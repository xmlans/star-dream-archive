// Runs only inside the cached Browsertrix image with --network none.
// The origin used by the crawler (port 8111) does not exist in this container.
const http = require("node:http");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const { setTimeout: delay } = require("node:timers/promises");
const puppeteer = require("/app/node_modules/puppeteer-core");

const { json } = require("node:stream/consumers");
const origin = "http://127.0.0.1:8113";
let manifest, files;
const fetched = new Set();

const server = http.createServer((req, res) => {
  const path = new URL(req.url, origin).pathname;
  if (path === "/replay/sw.js" || path === "/replay/ui.js") {
    res.setHeader("Content-Type", "application/javascript");
    return res.end(fs.readFileSync("/app/html/rwp/" + path.split("/").pop()));
  }
  if (path === "/replay.json") {
    res.setHeader("Content-Type", "application/json");
    return res.end(JSON.stringify(manifest));
  }
  if (path.startsWith("/explore/")) {
    res.setHeader("Content-Type", "text/html");
    return res.end(`<!doctype html><script src="/replay/ui.js"></script>
      <replay-web-page replayBase="/replay/" deepLink noCache="true"
        source="${origin}/replay.json" style="display:block;height:100vh"></replay-web-page>`);
  }
  const file = /^\/(\d+)\.wacz$/.exec(path);
  if (!file || !files[file[1]]) return res.writeHead(404).end();
  const bytes = files[file[1]];
  res.setHeader("Accept-Ranges", "bytes");
  res.setHeader("Content-Type", "application/octet-stream");
  const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range || "");
  const start = !range ? 0 : range[1] ? Number(range[1]) : Math.max(0, bytes.length - Number(range[2]));
  const end = range && range[1] && range[2] ? Math.min(bytes.length-1, Number(range[2])) : bytes.length-1;
  if (start > end) return res.writeHead(416).end();
  if (range) {
    res.statusCode = 206;
    res.setHeader("Content-Range", `bytes ${start}-${end}/${bytes.length}`);
  }
  res.setHeader("Content-Length", end-start+1);
  if (req.method === "GET") fetched.add(path);
  return res.end(bytes.subarray(start,end+1));
});

async function run() {
  const { resources, links } = await json(process.stdin);
  manifest = { resources: resources.map(({name, size, hash}, i) =>
    ({name, size, hash, path: origin + "/" + i + ".wacz"})) };
  files = resources.map(({archive}) => Buffer.from(archive, "base64"));
  await new Promise(resolve => server.listen(8113, "127.0.0.1", resolve));
  const browser = await puppeteer.launch({
    executablePath: "/usr/bin/chromium-browser",
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking",
      "--user-agent=Star Dream AI support@xmyun.org"],
  });
  try {
    for (const link of links) {
      const page = await browser.newPage();
      const url = new URL(link,origin);
      assert.equal(url.origin,origin);
      const params = new URLSearchParams(url.hash.slice(1));
      const slug = new URL(params.get("url")).pathname.slice(1);
      assert.ok(["one","two"].includes(slug));
      assert.match(params.get("ts"), /^\d{14}$/);
      page.on("pageerror", err => console.error(err.message));
      page.on("requestfailed", req => console.error(req.url(), req.failure()?.errorText));
      await page.goto(url.href);
      let frames;
      const deadline = Date.now()+15000;
      while (Date.now() < deadline) {
        frames = await Promise.all(page.frames().map(async frame => ({
          url: frame.url(),
          text: await frame.evaluate(() => document.body?.innerText || "").catch(() => ""),
        })));
        if (frames.some(frame => frame.url.startsWith(origin+"/replay/") &&
            frame.text.trim() === "archive-test-" + slug)) break;
        await delay(150);
      }
      assert.ok(frames.some(frame => frame.url.startsWith(origin+"/replay/") &&
          frame.text.trim() === "archive-test-" + slug), JSON.stringify(frames).slice(0,1200));
      await page.close();
    }
    assert.equal(fetched.size, resources.length);
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; })
  .finally(() => server.close());
