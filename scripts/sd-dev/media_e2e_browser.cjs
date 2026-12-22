// Real-stack E2E browser verification helper for /admin/media, /library, /search, and zh-Hans.
// Executed inside webrecorder/browsertrix-crawler:latest with stdin JSON config.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { json } = require("node:stream/consumers");
const puppeteer = require("/app/node_modules/puppeteer-core");

const SAMPLE_DIR = "/tmp/sd-e2e-samples";

function deepHelperSource() {
  return `
    function deepQueryAll(root, selector) {
      const results = [];
      const visit = (node) => {
        if (!node) return;
        if (node.querySelectorAll) {
          for (const el of node.querySelectorAll(selector)) {
            results.push(el);
          }
        }
        const children = node.children || [];
        for (const child of children) {
          if (child.shadowRoot) visit(child.shadowRoot);
          visit(child);
        }
        if (node instanceof ShadowRoot) {
          // already visited children above
        }
      };
      if (root.shadowRoot) visit(root.shadowRoot);
      visit(root);
      return results;
    }
    function deepQuery(root, selector) {
      return deepQueryAll(root, selector)[0] || null;
    }
  `;
}

async function waitForDeep(page, selector, timeout = 15000) {
  await page.waitForFunction(
    (sel, helper) => {
      eval(helper); // eslint-disable-line no-eval
      return Boolean(deepQuery(document, sel));
    },
    { timeout },
    selector,
    deepHelperSource(),
  );
}

async function waitForDeepMatch(page, predicateFnStr, arg = null, timeout = 15000) {
  await page.waitForFunction(
    (fnBody, payload, helper) => {
      eval(helper); // eslint-disable-line no-eval
      const fn = new Function("deepQuery", "deepQueryAll", "arg", fnBody);
      return Boolean(fn(deepQuery, deepQueryAll, payload));
    },
    { timeout },
    predicateFnStr,
    arg,
    deepHelperSource(),
  );
}

async function evalDeep(page, fnBody, arg = null) {
  return page.evaluate(
    (body, payload, helper) => {
      eval(helper); // eslint-disable-line no-eval
      const fn = new Function("deepQuery", "deepQueryAll", "arg", body);
      return fn(deepQuery, deepQueryAll, payload);
    },
    fnBody,
    arg,
    deepHelperSource(),
  );
}

async function switchLanguageToZhHans(page) {
  await waitForDeep(page, "btrix-user-language-select");
  await evalDeep(
    page,
    `
      const picker = deepQuery(document, "btrix-user-language-select");
      if (!picker || !picker.shadowRoot) throw new Error("Missing language picker");
      const btn = picker.shadowRoot.querySelector("sl-button");
      if (!btn) throw new Error("Missing language trigger button");
      btn.click();
    `,
  );
  await waitForDeepMatch(
    page,
    `
      const picker = deepQuery(document, "btrix-user-language-select");
      const item = picker?.shadowRoot?.querySelector('sl-menu-item[value="zh-Hans"]');
      return Boolean(item);
    `,
  );
  await evalDeep(
    page,
    `
      const picker = deepQuery(document, "btrix-user-language-select");
      const item = picker.shadowRoot.querySelector('sl-menu-item[value="zh-Hans"]');
      if (!item) throw new Error("zh-Hans option missing from btrix-user-language-select");
      item.click();
    `,
  );
  await page.waitForFunction(
    () => document.documentElement.lang.toLowerCase().startsWith("zh"),
    { timeout: 10000 },
  );
}

function attachErrorGuards(page, errors, state) {
  page.on("pageerror", (err) => {
    // The book's javascript: link leads to no chapter
    if (state.book && err.message === "No Section Found") return;
    errors.push(`pageerror: ${err.message}`);
  });
  page.on("console", (entry) => {
    if (entry.type() === "error") {
      const text = entry.text();
      // What the test book tries is blocked, and the browser says so
      if (state.book && /sandboxed|Content Security Policy/.test(text)) {
        state.blocked = (state.blocked || 0) + 1;
        return;
      }
      if (state.expect404 && text.includes("404 (Not Found)")) {
        return;
      }
      errors.push(`console.error: ${text}`);
    }
  });
}

/** What the hostile book's site gets to see */
const evilVisits = [];
const EVIL_PORT = 18099;
const evilSite = http.createServer((request, response) => {
  evilVisits.push(request.url);
  response.writeHead(204).end();
});

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Reports the step, and keeps a picture of it if /shots is mounted. */
async function shoot(page, name) {
  console.error(`step: ${name}`);
  if (fs.existsSync("/shots")) {
    await page.screenshot({ path: `/shots/${name}.png`, fullPage: name === "admin-uploaded" });
  }
}

async function chooseFiles(page, host, selector, files) {
  const handle = await page.evaluateHandle(
    (tag, sel, helper) => {
      eval(helper); // eslint-disable-line no-eval
      return deepQuery(document, tag).shadowRoot.querySelector(sel);
    },
    host,
    selector,
    deepHelperSource(),
  );
  const input = handle.asElement();
  assert(input, `Missing ${selector}`);
  await input.uploadFile(...files);
  await handle.dispose();
}

/** The book tries to run scripts, load pictures from elsewhere and leave the page. */
async function readBook(page, baseUrl, id, errors, state) {
  state.book = true;
  await evalDeep(
    page,
    `deepQuery(document, "btrix-sd-portal").shadowRoot.querySelector('a[href^="/library/read/"]').click();`,
  );
  const reader = `
    const root = deepQuery(document, "btrix-sd-reader")?.shadowRoot;
    const frame = root?.querySelector("iframe");
    const text = frame?.contentDocument?.body?.textContent || "";
    const percent = parseInt(root?.querySelector("footer span")?.textContent || "-1");
    const press = (label) => {
      const button = Array.from(root.querySelectorAll("button")).find((b) => b.textContent.trim() === label || b.ariaLabel === label);
      if (!button) throw new Error("Missing button " + label);
      button.click();
    };
  `;
  await waitForDeepMatch(
    page,
    reader + `return text.includes("Second edition") && percent >= 0 && frame.getBoundingClientRect().height > 400;`,
  );
  assert.equal(new URL(page.url()).pathname, `/library/read/${id}`);
  assert((await page.title()).startsWith("E2E Starlight Manual"));
  await sleep(500);
  await shoot(page, "reader-light");
  const first = await evalDeep(
    page,
    reader +
      `
      const link = frame.contentDocument.querySelector("#bad");
      link.click();
      return { percent, sandbox: frame.sandbox.value, ran: Boolean(window.pwned || frame.contentWindow.pwned) };
    `,
  );
  assert.equal(first.sandbox, "allow-same-origin");
  assert.equal(first.ran, false, "The book ran a script");
  assert(state.blocked > 0, "The browser reported nothing blocked");

  // Turn pages with the button and the keyboard
  await evalDeep(page, reader + `press("Next page");`);
  await waitForDeepMatch(page, reader + `return percent > arg;`, first.percent);
  const second = await evalDeep(page, reader + `return percent;`);
  await page.keyboard.press("ArrowRight");
  await waitForDeepMatch(page, reader + `return percent > arg;`, second);

  // Contents, larger text and a dark page, all remembered
  await evalDeep(page, reader + `press("Contents");`);
  await sleep(200);
  await shoot(page, "reader-contents");
  await evalDeep(page, reader + `press("Chapter 3");`);
  await waitForDeepMatch(page, reader + `return text.includes("Third part");`);
  await evalDeep(page, reader + `press("Text and background");`);
  await sleep(200);
  await evalDeep(page, reader + `press("Larger text");`);
  await evalDeep(page, reader + `press("Dark");`);
  await sleep(500);
  await shoot(page, "reader-dark");
  const settled = await evalDeep(page, reader + `return percent;`);
  await page.setViewport({ width: 390, height: 780 });
  await page.reload({ waitUntil: "domcontentloaded" });
  await waitForDeepMatch(page, reader + `return text.includes("Third part") && percent >= 0;`);
  await sleep(500);
  await shoot(page, "reader-phone");
  const again = await evalDeep(
    page,
    reader +
      `
      const style = frame.contentWindow.getComputedStyle(frame.contentDocument.querySelector("p"));
      return { color: style.color, background: frame.contentWindow.getComputedStyle(frame.contentDocument.body).backgroundColor,
        size: JSON.parse(localStorage.getItem("sd.reader")).size, wide: document.documentElement.scrollWidth };
    `,
  );
  assert.deepEqual(again, { color: "rgb(222, 218, 233)", background: "rgb(28, 26, 38)", size: 110, wide: 390 });
  assert(settled > 50, `Chapter 3 is at ${settled}%`);
  assert.deepEqual(evilVisits, [], "The book loaded something from another site");
  // The same address does answer outside the book
  await page.evaluate(
    () =>
      new Promise((resolve) => {
        const image = new Image();
        image.onload = image.onerror = resolve;
        image.src = "http://evil.test/control.png";
      }),
  );
  assert.deepEqual(evilVisits, ["/control.png"]);
  await page.setViewport({ width: 800, height: 600 });

  // A book that isn't there
  state.expect404 = true;
  await page.goto(`${baseUrl}/library/read/00000000-0000-4000-8000-000000000000`, { waitUntil: "domcontentloaded" });
  await waitForDeepMatch(page, reader + `return root?.querySelector("[role=alert]")?.textContent.includes("isn't available");`);
  state.expect404 = false;
  state.book = false;
}

/** Speed and position survive a reload. */
async function listen(page, title) {
  const player = `
    const root = deepQuery(document, "btrix-sd-portal")?.shadowRoot;
    const card = Array.from(root?.querySelectorAll(".media-item") || []).find((li) => li.textContent.includes(arg.title));
    const audio = card?.querySelector("audio");
    const speed = card?.querySelector("select");
  `;
  await evalDeep(
    page,
    player +
      `
      speed.value = "1.5";
      speed.dispatchEvent(new Event("change"));
      audio.currentTime = 600;
      return audio.play();
    `,
    { title },
  );
  await waitForDeepMatch(page, player + `return audio.currentTime > 600.5 && audio.playbackRate === 1.5;`, { title });
  await evalDeep(page, player + `audio.pause();`, { title });
  await sleep(200);
  await page.reload({ waitUntil: "domcontentloaded" });
  await waitForDeepMatch(page, player + `return card?.textContent.includes("Continues from 10:0") && speed.value === "1.5";`, { title });
  await shoot(page, "audio");
  await evalDeep(page, player + `return audio.play();`, { title });
  await waitForDeepMatch(page, player + `return audio.currentTime > 600 && audio.playbackRate === 1.5;`, { title });
  await evalDeep(page, player + `audio.pause();`, { title });
}

async function run() {
  const cfg = await json(process.stdin);
  const baseUrl = cfg.baseUrl.replace(/\/$/, "");
  fs.mkdirSync(SAMPLE_DIR, { recursive: true });

  const sampleFiles = {
    trash: path.join(SAMPLE_DIR, "e2e_trash.pdf"),
    text: path.join(SAMPLE_DIR, "notes.txt"),
    epubNew: path.join(SAMPLE_DIR, "second-edition.epub"),
    pdf: path.join(SAMPLE_DIR, "e2e-atlas.pdf"),
    epub: path.join(SAMPLE_DIR, "e2e-manual.epub"),
    mp3: path.join(SAMPLE_DIR, "e2e-echoes.mp3"),
    m4b: path.join(SAMPLE_DIR, "e2e-chapter.m4b"),
  };
  fs.writeFileSync(sampleFiles.pdf, Buffer.from(cfg.samples.pdfB64, "base64"));
  fs.writeFileSync(sampleFiles.trash, Buffer.concat([fs.readFileSync(sampleFiles.pdf), Buffer.from("trash")]));
  fs.writeFileSync(sampleFiles.text, "not a book");
  fs.writeFileSync(sampleFiles.epub, Buffer.from(cfg.samples.epubOldB64, "base64"));
  fs.writeFileSync(sampleFiles.epubNew, Buffer.from(cfg.samples.epubB64, "base64"));
  fs.writeFileSync(sampleFiles.mp3, Buffer.from(cfg.samples.mp3B64, "base64"));
  fs.writeFileSync(sampleFiles.m4b, Buffer.from(cfg.samples.m4bB64, "base64"));

  await new Promise((resolve) => evilSite.listen(EVIL_PORT, "127.0.0.1", resolve));
  const errors = [];
  const guardState = { expect404: false };
  const browser = await puppeteer.launch({
    executablePath: "/usr/bin/chromium-browser",
    // A step that hangs should say where
    protocolTimeout: 30000,
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--disable-background-networking",
      "--autoplay-policy=no-user-gesture-required",
      `--host-resolver-rules=MAP evil.test 127.0.0.1:${EVIL_PORT}`,
      "--user-agent=Star Dream AI support@xmyun.org",
    ],
  });

  try {
    // 1. Unauthenticated incognito context: empty library pre-check
    const publicCtx = await browser.createBrowserContext();
    const publicPage = await publicCtx.newPage();
    publicPage.setDefaultTimeout(15000);
    attachErrorGuards(publicPage, errors, guardState);

    await publicPage.goto(`${baseUrl}/library?kind=ebook`, {
      waitUntil: "domcontentloaded",
    });
    await waitForDeepMatch(
      publicPage,
      `
        const portal = deepQuery(document, "btrix-sd-portal");
        return Boolean(portal?.shadowRoot?.querySelector(".feedback"));
      `,
    );

    // 2. Superuser login on primary context via /log-in UI
    const adminPage = await browser.newPage();
    adminPage.setDefaultTimeout(15000);
    attachErrorGuards(adminPage, errors, guardState);

    await adminPage.goto(`${baseUrl}/log-in`, { waitUntil: "domcontentloaded" });
    await waitForDeepMatch(
      adminPage,
      `
        const login = deepQuery(document, "btrix-log-in");
        const email = login?.shadowRoot?.querySelector("#email");
        const btn = login?.shadowRoot?.querySelector('sl-button[type="submit"]');
        return Boolean(email && btn && !btn.disabled);
      `,
    );

    // Focus Shoelace internal input and type so ElementInternals form value updates
    await evalDeep(
      adminPage,
      `
        const login = deepQuery(document, "btrix-log-in");
        login.shadowRoot.querySelector("#email").shadowRoot.querySelector("input").focus();
      `,
    );
    await adminPage.keyboard.type(cfg.email);
    await evalDeep(
      adminPage,
      `
        const login = deepQuery(document, "btrix-log-in");
        login.shadowRoot.querySelector("#password").shadowRoot.querySelector("input").focus();
      `,
    );
    await adminPage.keyboard.type(cfg.password);

    await evalDeep(
      adminPage,
      `
        const login = deepQuery(document, "btrix-log-in");
        const submitBtn = login?.shadowRoot?.querySelector('sl-button[type="submit"]');
        if (!submitBtn) throw new Error("Missing login submit button");
        submitBtn.click();
      `,
    );
    // Wait until logged in and redirected to /admin
    await waitForDeep(adminPage, "btrix-sd-admin-tabs", 20000);

    // 3. Check /admin/storage shows both minio-a and minio-b
    await evalDeep(
      adminPage,
      `
        const tabs = deepQuery(document, "btrix-sd-admin-tabs");
        const link = tabs.shadowRoot.querySelector('a[href="/admin/storage"]');
        if (!link) throw new Error("Missing Storage admin tab");
        link.click();
      `,
    );
    await waitForDeepMatch(
      adminPage,
      `
        const page = deepQuery(document, "btrix-sd-storage");
        const text = page?.shadowRoot?.textContent || "";
        return text.includes("minio-a") && text.includes("minio-b");
      `,
    );

    // 4. Navigate to /admin/media, configure external links, upload 4 formats
    await evalDeep(
      adminPage,
      `
        const tabs = deepQuery(document, "btrix-sd-admin-tabs");
        const link = tabs.shadowRoot.querySelector('a[href="/admin/media"]');
        if (!link) throw new Error("Missing Media admin tab");
        link.click();
      `,
    );
    await waitForDeep(adminPage, "btrix-sd-media");
    await waitForDeepMatch(
      adminPage,
      `
        const media = deepQuery(document, "btrix-sd-media");
        const inputs = media?.shadowRoot?.querySelectorAll("section form sl-input");
        return Boolean(inputs && inputs.length >= 2 && !inputs[0].disabled);
      `,
    );

    // Configure Calibre-Web & Audiobookshelf URLs
    await evalDeep(
      adminPage,
      `
        const media = deepQuery(document, "btrix-sd-media");
        const inputs = media.shadowRoot.querySelectorAll("section form sl-input");
        inputs[0].value = arg.ebook;
        inputs[0].dispatchEvent(new Event("sl-input", { bubbles: true, composed: true }));
        inputs[1].value = arg.audiobook;
        inputs[1].dispatchEvent(new Event("sl-input", { bubbles: true, composed: true }));
        const btn = media.shadowRoot.querySelector('section form sl-button[type="submit"]');
        btn.click();
      `,
      cfg.services,
    );
    await waitForDeepMatch(
      adminPage,
      `
        const media = deepQuery(document, "btrix-sd-media");
        const btn = media?.shadowRoot?.querySelector('section form sl-button[type="submit"]');
        const inputs = media?.shadowRoot?.querySelectorAll("section form sl-input");
        return Boolean(btn && !btn.loading && inputs?.[0]?.value === arg.ebook && inputs?.[1]?.value === arg.audiobook);
      `,
      cfg.services,
    );

    // Send all files at once, with one that isn't a book
    const formats = ["pdf", "epub", "mp3", "m4b"];
    const queueState = `
      const uploader = deepQuery(document, "btrix-sd-media-uploader");
      const items = Array.from(uploader?.shadowRoot?.querySelectorAll("li") || []);
    `;
    await chooseFiles(adminPage, "btrix-sd-media-uploader", "#files", [
      ...formats.map((fmt) => sampleFiles[fmt]),
      sampleFiles.trash,
      sampleFiles.text,
    ]);
    await waitForDeepMatch(
      adminPage,
      queueState +
        `
        const text = items.map((li) => li.textContent);
        return text.filter((t) => t.includes("Uploaded")).length === 5
          && text.filter((t) => t.includes("Only PDF, EPUB, MP3 and M4B")).length === 1
          && deepQuery(document, "btrix-sd-media").shadowRoot.querySelectorAll("tbody tr").length === 5;
      `,
      null,
      60000,
    );
    await shoot(adminPage, "admin-uploaded");

    // The file name is the first title. Delete the spare one.
    const rowScript = `
      const root = deepQuery(document, "btrix-sd-media").shadowRoot;
      const row = Array.from(root.querySelectorAll("tbody tr")).find((tr) => tr.textContent.includes(arg.title));
      const press = (scope, label) => {
        const button = Array.from(scope.querySelectorAll("sl-button")).find((b) => b.textContent.trim() === label);
        if (!button) throw new Error("Missing button " + label);
        button.click();
      };
      const dialog = (label) => Array.from(root.querySelectorAll("sl-dialog")).find((d) => d.label === label);
    `;
    await evalDeep(adminPage, rowScript + `press(row, "Delete");`, { title: "e2e trash" });
    await waitForDeepMatch(adminPage, rowScript + `return dialog("Delete file").open;`, {});
    await sleep(400);
    await shoot(adminPage, "admin-delete");
    await evalDeep(adminPage, rowScript + `press(dialog("Delete file"), "Delete");`, {});
    await waitForDeepMatch(
      adminPage,
      rowScript + `return !row && !dialog("Delete file").open && root.querySelectorAll("tbody tr").length === 4;`,
      { title: "e2e trash" },
    );

    // Read uploaded IDs from table and verify all 4 are Private
    const uploadedIds = await evalDeep(
      adminPage,
      `
        const media = deepQuery(document, "btrix-sd-media");
        const out = {};
        for (const tr of media.shadowRoot.querySelectorAll("tbody tr")) {
          const fmt = tr.querySelector("td:nth-child(2)")?.textContent?.trim().toLowerCase();
          const id = tr.querySelector("td:nth-child(1) .font-mono")?.textContent?.trim();
          const vis = tr.querySelector("td:nth-child(4)")?.textContent || "";
          if (!vis.includes("Private")) throw new Error("Expected Private badge before publishing: " + fmt);
          out[fmt] = id;
        }
        return out;
      `,
    );
    for (const fmt of formats) {
      assert(uploadedIds[fmt], `Missing uploaded id for ${fmt}`);
    }

    // Verify fail-private in incognito context BEFORE publishing
    for (const kind of ["ebook", "audiobook"]) {
      await publicPage.goto(`${baseUrl}/library?kind=${kind}`, {
        waitUntil: "domcontentloaded",
      });
      await waitForDeepMatch(
        publicPage,
        `
          const portal = deepQuery(document, "btrix-sd-portal");
          return Boolean(portal?.shadowRoot?.querySelector(".feedback"));
        `,
      );
      const count = await evalDeep(
        publicPage,
        `return deepQuery(document, "btrix-sd-portal").shadowRoot.querySelectorAll(".media-item").length;`,
      );
      assert.equal(count, 0, `Private items leaked on /library?kind=${kind}`);
    }
    guardState.expect404 = true;
    try {
      for (const fmt of formats) {
        const status = await publicPage.evaluate(async (id) => {
          const res = await fetch(`/api/sd/public/media/${encodeURIComponent(id)}/content`);
          return res.status;
        }, uploadedIds[fmt]);
        assert.equal(status, 404, `Private ${fmt} content should return 404`);
      }
    } finally {
      guardState.expect404 = false;
    }

    // Publish all 4 items via /admin/media Edit publication dialog
    for (const fmt of formats) {
      const meta = cfg.items[fmt];
      await evalDeep(
        adminPage,
        `
          const media = deepQuery(document, "btrix-sd-media");
          const rows = Array.from(media.shadowRoot.querySelectorAll("tbody tr"));
          const row = rows.find(r => r.querySelector("td:nth-child(2)")?.textContent?.trim().toLowerCase() === arg);
          if (!row) throw new Error("Missing row for " + arg);
          row.querySelector("sl-button").click();
        `,
        fmt,
      );
      await waitForDeepMatch(
        adminPage,
        `
          const media = deepQuery(document, "btrix-sd-media");
          const dlg = media?.shadowRoot?.querySelector("sl-dialog");
          return Boolean(dlg && dlg.open);
        `,
      );
      await evalDeep(
        adminPage,
        `
          const media = deepQuery(document, "btrix-sd-media");
          const form = media.shadowRoot.querySelector("#sd-media-pub-form");
          const inputs = form.querySelectorAll("sl-input");
          inputs[0].value = arg.title;
          inputs[0].dispatchEvent(new Event("sl-input", { bubbles: true, composed: true }));
          inputs[1].value = arg.authors.join(", ");
          inputs[1].dispatchEvent(new Event("sl-input", { bubbles: true, composed: true }));
          const desc = form.querySelector("sl-textarea");
          desc.value = arg.description;
          desc.dispatchEvent(new Event("sl-input", { bubbles: true, composed: true }));
          const switches = form.querySelectorAll("sl-switch");
          if (Boolean(switches[0].checked) !== Boolean(arg.public)) switches[0].click();
          if (Boolean(switches[1].checked) !== Boolean(arg.allowDownload)) switches[1].click();
          const saveBtn = media.shadowRoot.querySelector('sl-button[form="sd-media-pub-form"]');
          saveBtn.click();
        `,
        meta,
      );
      await waitForDeepMatch(
        adminPage,
        `
          const media = deepQuery(document, "btrix-sd-media");
          const dlg = media?.shadowRoot?.querySelector("sl-dialog");
          const rows = Array.from(media?.shadowRoot?.querySelectorAll("tbody tr") || []);
          const row = rows.find(r => r.querySelector("td:nth-child(2)")?.textContent?.trim().toLowerCase() === arg.fmt);
          const vis = row?.querySelector("td:nth-child(4)")?.textContent || "";
          return Boolean(dlg && !dlg.open && vis.includes("Public"));
        `,
        { fmt },
      );
    }

    // Replace the published EPUB: same id, still public, still the same title
    await evalDeep(adminPage, rowScript + `press(row, "Replace file");`, { title: cfg.items.epub.title });
    await waitForDeepMatch(adminPage, rowScript + `return dialog("Replace file").open;`, {});
    await chooseFiles(adminPage, "btrix-sd-media", "#replacement", [sampleFiles.epubNew]);
    await evalDeep(adminPage, rowScript + `press(dialog("Replace file"), "Replace file");`, {});
    await waitForDeepMatch(
      adminPage,
      queueState + `return items.some((li) => li.textContent.includes("Replaced"));`,
      null,
      30000,
    );
    const replaced = await evalDeep(
      adminPage,
      rowScript + `return { id: row.querySelector(".font-mono").textContent.trim(), text: row.textContent };`,
      { title: cfg.items.epub.title },
    );
    assert.equal(replaced.id, uploadedIds.epub);
    assert(replaced.text.includes("Public"));

    // 5. Public /library?kind=ebook verification
    await publicPage.goto(`${baseUrl}/library?kind=ebook`, {
      waitUntil: "domcontentloaded",
    });
    await waitForDeepMatch(
      publicPage,
      `
        const portal = deepQuery(document, "btrix-sd-portal");
        return (portal?.shadowRoot?.querySelectorAll(".media-item")?.length || 0) === 2;
      `,
    );
    const ebookView = await evalDeep(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal").shadowRoot;
        return {
          h1: root.querySelector("h1")?.textContent?.trim(),
          serviceHref: root.querySelector(".service")?.getAttribute("href"),
          items: Array.from(root.querySelectorAll(".media-item")).map(li => ({
            title: li.querySelector("h2")?.textContent?.trim(),
            readPdf: li.querySelector('.media-actions a:not([download])')?.getAttribute("href") || null,
            download: li.querySelector('.media-actions a[download]')?.getAttribute("href") || null,
          })),
        };
      `,
    );
    assert.equal(ebookView.h1, "E-books");
    assert.equal(ebookView.serviceHref, cfg.services.ebook);
    const pdfCard = ebookView.items.find((x) => x.title === cfg.items.pdf.title);
    const epubCard = ebookView.items.find((x) => x.title === cfg.items.epub.title);
    assert(pdfCard && pdfCard.readPdf && pdfCard.download, "PDF card should have Read PDF and Download");
    assert.equal(epubCard?.readPdf, `/library/read/${uploadedIds.epub}`);
    assert(epubCard.download, "EPUB card should have Download");

    await readBook(publicPage, baseUrl, uploadedIds.epub, errors, guardState);

    // Public /library?kind=audiobook + Chromium <audio controls> playback
    await publicPage.goto(`${baseUrl}/library?kind=audiobook`, {
      waitUntil: "domcontentloaded",
    });
    await waitForDeepMatch(
      publicPage,
      `
        const portal = deepQuery(document, "btrix-sd-portal");
        return (portal?.shadowRoot?.querySelectorAll(".media-item")?.length || 0) === 2;
      `,
    );
    const audioCheck = await evalDeep(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal").shadowRoot;
        const serviceHref = root.querySelector(".service")?.getAttribute("href");
        const audios = Array.from(root.querySelectorAll("audio"));
        for (const a of audios) {
          a.preload = "auto";
          a.load();
        }
        return {
          h1: root.querySelector("h1")?.textContent?.trim(),
          serviceHref,
          audioCount: audios.length,
          controls: audios.every(a => a.controls),
          downloads: Array.from(root.querySelectorAll('.media-actions a[download]')).length,
        };
      `,
    );
    assert.equal(audioCheck.h1, "Audiobooks");
    assert.equal(audioCheck.serviceHref, cfg.services.audiobook);
    assert.equal(audioCheck.audioCount, 2);
    assert.equal(audioCheck.controls, true);
    assert.equal(audioCheck.downloads, 1, "Only MP3 has allowDownload=true");

    // Wait for Chromium to load audio metadata over HTTP Range/GET with zero errors
    await waitForDeepMatch(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal").shadowRoot;
        const audios = Array.from(root.querySelectorAll("audio"));
        return audios.length === 2 && audios.every(a => a.readyState >= 1 && !a.error);
      `,
    );
    const audioPlaybackErrors = await evalDeep(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal").shadowRoot;
        return Array.from(root.querySelectorAll(".listen small")).filter(s => !s.hidden).length;
      `,
    );
    assert.equal(audioPlaybackErrors, 0, "Audio element reported playback error");
    await listen(publicPage, cfg.items.mp3.title);

    // Cross-library search from / -> /search?scope=all&q=E2E
    await publicPage.goto(`${baseUrl}/`, { waitUntil: "domcontentloaded" });
    await waitForDeepMatch(
      publicPage,
      `
        const portal = deepQuery(document, "btrix-sd-portal");
        return Boolean(portal?.shadowRoot?.querySelector('select[name="scope"] option[value="all"]'));
      `,
    );
    await evalDeep(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal").shadowRoot;
        const form = root.querySelector("form");
        form.elements.scope.value = "all";
        form.elements.scope.dispatchEvent(new Event("change"));
        form.elements.q.value = "E2E";
      `,
    );
    await Promise.all([
      publicPage.waitForNavigation({ waitUntil: "domcontentloaded" }),
      evalDeep(
        publicPage,
        `deepQuery(document, "btrix-sd-portal").shadowRoot.querySelector("form").requestSubmit();`,
      ),
    ]);
    assert.equal(
      new URL(publicPage.url()).pathname + new URL(publicPage.url()).search,
      "/search?scope=all&q=E2E",
    );
    await waitForDeepMatch(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal")?.shadowRoot;
        return (root?.querySelectorAll(".media-item")?.length || 0) === 4;
      `,
    );

    // 6. Chinese UI switching (zh-Hans) on /library and /admin/media
    await publicPage.goto(`${baseUrl}/library?kind=ebook`, {
      waitUntil: "domcontentloaded",
    });
    await waitForDeepMatch(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal")?.shadowRoot;
        return (root?.querySelectorAll(".media-item")?.length || 0) === 2;
      `,
    );
    await switchLanguageToZhHans(publicPage);
    await waitForDeepMatch(
      publicPage,
      `
        const root = deepQuery(document, "btrix-sd-portal")?.shadowRoot;
        const text = root?.textContent || "";
        return root?.querySelector("h1")?.textContent?.trim() === "电子书"
          && text.includes("打开 Calibre-Web")
          && text.includes("阅读 PDF")
          && text.includes("下载");
      `,
    );

    // Switch to zh-Hans on authenticated /account/settings -> navigate to /admin/media
    await adminPage.goto(`${baseUrl}/account/settings`, {
      waitUntil: "domcontentloaded",
    });
    await waitForDeep(adminPage, "btrix-account-settings");
    await switchLanguageToZhHans(adminPage);

    // Navigate via SPA to /admin/media so authState stays intact
    await waitForDeepMatch(
      adminPage,
      `
        const appBar = deepQuery(document, "btrix-app-bar");
        return Boolean(appBar?.shadowRoot?.querySelector('sl-button[href="/admin"]'));
      `,
    );
    await evalDeep(
      adminPage,
      `
        const appBar = deepQuery(document, "btrix-app-bar");
        const orgsBtn = appBar.shadowRoot.querySelector('sl-button[href="/admin"]');
        orgsBtn.click();
      `,
    );
    await waitForDeep(adminPage, "btrix-sd-admin-tabs");
    await evalDeep(
      adminPage,
      `
        const tabs = deepQuery(document, "btrix-sd-admin-tabs");
        tabs.shadowRoot.querySelector('a[href="/admin/media"]').click();
      `,
    );
    await waitForDeepMatch(
      adminPage,
      `
        const media = deepQuery(document, "btrix-sd-media");
        return media?.shadowRoot?.querySelector("h1")?.textContent?.trim() === "媒体库";
      `,
    );

    assert.equal(errors.length, 0, `Browser errors detected:\n${errors.join("\n")}`);
    process.stdout.write(JSON.stringify({ ok: true, ids: uploadedIds }) + "\n");
  } finally {
    await browser.close();
    evilSite.close();
  }
}

run().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
