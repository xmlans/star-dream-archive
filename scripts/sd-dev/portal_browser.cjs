// Isolated Lit component test. Only localhost fixtures exist in this container.
const http = require("node:http");
const { json } = require("node:stream/consumers");
const assert = require("node:assert/strict");
const puppeteer = require("/app/node_modules/puppeteer-core");

let modules;
const origin = "http://127.0.0.1:8114";
const imports = {
  "lit": "/lit-element/lit-element.js",
  "lit-html": "/lit-html/lit-html.js",
  "@lit/reactive-element": "/@lit/reactive-element/reactive-element.js",
  "lit/decorators.js": "/decorators.js",
  "@lit/localize": "/localize.js",
  "@/classes/BtrixElement": "/base.js",
  "@/features/": "/features/",
  "~assets/images/thumbnails/": "/thumbnails/",
};
const coll = {id:"books",name:"Books",slug:"books",orgSlug:"demo",oid:"org",pageCount:1};
const item = {
  url:"https://example.test/one", title:"Archive", ts:"2024-02-29T23:55:33",
  orgSlug:"demo", collections:[coll],
  externalLinks:[{label:"Mirror",url:"https://mirror.test/"}],
};
let limited = true;
const server = http.createServer((req,res) => {
  const url = new URL(req.url,origin);
  const path = url.pathname;
  if (Object.hasOwn(modules,path)) {
    res.setHeader("Content-Type","text/javascript");
    return res.end(modules[path]);
  }
  if (path.startsWith("/api/")) {
    const send = obj => {
      res.setHeader("Content-Type","application/json");
      res.end(JSON.stringify(obj));
    };
    const paging = {page:1, pageSize:20,total:1};
    switch (path) {
      case "/api/sd/public/portal":
        return send({siteName:"Local Archive", portalIntro:"Local test",featuredCollections:[coll],recentCollections:[],
          stats:{collections:1,downloadable:1,pages:1280,bytes:4560000,byType:{
            crawl:{items:2,pages:1200,bytes:4000000},upload:{items:1,pages:80,bytes:560000}}}});
      case "/api/sd/public/search":
        if (limited) {
          limited=false;
          return res.writeHead(429).end();
        }
        return send({...paging,items:[item]});
      case "/api/sd/public/captures":
        return send({...paging,years:[{year:2024,count:1}],items:[item]});
      case "/api/sd/public/collections":
        return send({...paging,items:[coll],orgs:[{name:"Demo",oid:"org",slug:"demo"}]});
      case "/api/sd/public/media": {
        const kind = url.searchParams.get("kind");
        const q = url.searchParams.get("q") || "";
        const page = Number(url.searchParams.get("page"));
        const media = {id:"book", title:"The Archive", authors:["A & B"], orgName:"Demo",
          description:"A local fixture", size:1234, format:"pdf", allowDownload:true};
        const serviceUrl = kind === "ebook" ? "https://books.example.test/" : "/listen/";
        const items = kind === "audiobook" ? [{...media,id:"audio",format:"mp3",allowDownload:false}]
          : (q && q !== "A & B") ? [] : [page === 1 ? media : {...media,id:"text",format:"epub",allowDownload:false}];
        return send({kind,serviceUrl,items,page,pageSize:1,total:kind === "ebook" && items.length ? 2 : items.length});
      }
      default: return res.writeHead(404).end();
    }
  }
  res.setHeader("Content-Type","text/html;charset=utf-8");
  res.end(`<!doctype html><html lang="en"><script type="importmap">${JSON.stringify({imports})}</script>
    <script type="module">
      import {configureLocalization} from "@lit/localize";
      import "/pages/sd-portal";
      import "/features/sd/site-download";
      import "/features/sd/external-links-editor";
      window.setLocale=configureLocalization({sourceLocale:"en",targetLocales:["zh-Hans"],
        loadLocale:()=>import("/zh.js")}).setLocale;
      const el=document.createElement("btrix-sd-portal");
      el.path=location.pathname+location.search;
      document.body.append(el);
    </script><body></body></html>`);
});

async function test() {
  const browser=await puppeteer.launch({
    executablePath:"/usr/bin/chromium-browser", headless:true,
    args:["--no-sandbox","--disable-dev-shm-usage","--disable-background-networking",
      "--user-agent=Star Dream AI support@xmyun.org"],
  });
  try {
    const page=await browser.newPage();
    page.setDefaultTimeout(5000);
    await page.emulateTimezone("America/Los_Angeles");
    page.on("pageerror", e=>console.error(e.message));
    page.on("console", entry=>{if(entry.type()==="error") console.error(entry.text());});
    const ready = async selector => {
      await page.waitForFunction(s=>document.querySelector("btrix-sd-portal")?.shadowRoot?.querySelector(s),{},selector);
    };
    const read = (selector,prop="textContent") => page.evaluate((s,p)=>
      document.querySelector("btrix-sd-portal").shadowRoot.querySelector(s)[p], selector,prop)
      .then(value=>typeof value==="string" ? value.trim().replace(/\s+/g," ") : value);
    let release;
    const hold = new Promise(resolve => { release = resolve; });
    await page.setRequestInterception(true);
    page.on("request", async request => {
      if (request.url() === origin+"/api/sd/public/portal") await hold;
      await request.continue();
    });
    await page.goto(origin, {waitUntil:"domcontentloaded"});
    await ready(".feedback");
    assert.match(await read(".feedback"),/Loading/);
    assert.equal(await read("#query","disabled"),false);
    release();
    await ready(".cards a");
    assert.equal(await read("h1"),"Local Archive");
    assert.deepEqual(await page.evaluate(()=>Array.from(document.querySelector("btrix-sd-portal")
      .shadowRoot.querySelectorAll(".stats dd"), n=>n.textContent.trim())),
      ["4.56 MB","4 MB","560 KB","1,280","1,200","80","3","1","1"]);
    assert.deepEqual(await page.evaluate(()=>Array.from(document.querySelector("btrix-sd-portal")
      .shadowRoot.querySelectorAll(".telegram a"), n=>[n.href,n.rel,n.target])), [
      ["https://t.me/stardreamarchive","noopener noreferrer","_blank"],
      ["https://t.me/stardreamarchive?direct","noopener noreferrer","_blank"],
    ]);
    const topics = await page.evaluate(()=>Array.from(document.querySelector("btrix-sd-portal")
      .shadowRoot.querySelectorAll(".newcomers li a"), n=>n.pathname+n.hash));
    assert.deepEqual(topics,["find","open","collections","read","download","request"].map(id=>"/guide#"+id));
    const downloads = await page.evaluate(async () => {
      const el = document.createElement("btrix-sd-site-download");
      el.org = "org A";
      el.collection = "books";
      document.body.append(el);
      const links = [];
      async function record(detail) {
        if (detail) el.onReplay(detail);
        await el.updateComplete;
        links.push(el.shadowRoot.querySelector("a[download]")?.getAttribute("href") ?? null);
      }
      await record({url:"https://one.test/path?key=private"});
      el.allowed = true;
      await record({view:"pages",url:"https://one.test:8443/path?key=private#part"});
      await record({url:"https://other.test/doc"});
      await record({view:"pages"});
      await record({url:"https://one.test/",replayNotFoundError:true});
      await record({url:"file:///test"});
      await record({url:"https://user@one.test"});
      await record({url:"https://one.test"});
      el.collection = "other";
      await record();
      el.remove();
      return links;
    });
    const base = "/api/public/orgs/org%20A/collections/books/download-site?host=";
    assert.deepEqual(downloads, [null,base+"one.test",base+"other.test",null,null,null,null,base+"one.test",null]);
    // Exercise the actual editor and its emitted detail. Emulate the event
    // contract only for the Shoelace controls absent from this isolated page.
    const edited = await page.evaluate(async ()=>{
      const editor=document.createElement("btrix-sd-external-links-editor");
      editor.links=[{id:"mirror-1",label:"Mirror",url:"https://mirror.test/"}];
      document.body.append(editor);
      await editor.updateComplete;
      const root=editor.shadowRoot;
      root.querySelector('[aria-label="Edit Mirror"]').click();
      await editor.updateComplete;
      const label=root.querySelector("sl-input");
      label.value=" Updated mirror ";
      label.dispatchEvent(new Event("sl-input"));
      let detail;
      editor.addEventListener("btrix-external-links-change",e=>{detail=e.detail;});
      root.querySelector('sl-button[variant="primary"]').click();
      editor.remove();
      return detail?.links;
    });
    assert.deepEqual(edited,[{id:"mirror-1",label:"Updated mirror",url:"https://mirror.test/"}]);
    assert.equal(await read(".cards a","pathname"),"/explore/demo/collections/books");
    await page.evaluate(()=>window.setLocale("zh-Hans"));
    assert.equal((await read("label")).trim(),"网址或页面标题");
    await page.setViewport({ width:390, height:844 });
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
    await page.evaluate(async () => {
      const el = document.querySelector("btrix-sd-portal");
      el.result = {siteName:"Local Archive",featuredCollections:[],recentCollections:[],
        stats:{collections:0,pages:null,bytes:null}};
      await el.updateComplete;
    });
    assert.equal(await read(".stats .total dd"),"—");
    assert.match(await read(".feedback"),/暂无/);
    await page.setViewport({ width:1440, height:900 });
    await page.goto(origin+"/collections?sort=name&org=demo&q=book");
    await ready(".cards a");
    assert.equal(await read("select[name=sort]","value"),"name");
    assert.equal(await read("select[name=org]","value"),"org");
    assert.equal(await read("input","value"),"book");
    await page.goto(origin+"/search?q=archive");
    await ready("[role=alert]");
    assert.match(await read("[role=alert]"),/Too many requests/);
    await page.evaluate(()=>document.querySelector("btrix-sd-portal").shadowRoot.querySelector("[role=alert]+button").click());
    await ready("article a");
    const target=await read("article a","href");
    assert.equal(target,origin+"/explore/demo/collections/books/replay#url=https%3A%2F%2Fexample.test%2Fone&ts=20240229235533");
    assert.equal(await page.evaluate(()=>document.querySelector("btrix-sd-portal").shadowRoot
      .querySelector("btrix-sd-external-links-list").shadowRoot.querySelector("a").href),"https://mirror.test/");
    await Promise.all([page.waitForNavigation(),page.evaluate(()=>{
      const form=document.querySelector("btrix-sd-portal").shadowRoot.querySelector("form");
      form.elements.q.value="example.test/one";
      form.elements.prefix.checked=true;
      form.requestSubmit();
    })]);
    assert.equal(page.url(),origin+"/search?url=https%3A%2F%2Fexample.test%2Fone&prefix=1");
    await ready("article time");
    assert.equal(await read("article time"),"2024-02-29 23:55:33 UTC");
    await ready("#day-2024-2-29");
    assert.equal(await read("article a","href"),target);
    await page.setViewport({ width:390, height:844 });
    await page.goto(origin);
    await ready(".stats");
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
    assert.equal(await read('.mast a[href*="audiobook"]',"search"),"?kind=audiobook");
    await page.evaluate(async () => {
      const el = document.querySelector("btrix-sd-portal");
      const form = el.shadowRoot.querySelector("form");
      form.elements.q.value="A & B";
      form.elements.scope.value="ebook";
      form.elements.scope.dispatchEvent(new Event("change"));
      await el.updateComplete;
    });
    assert.equal(await read("#query","placeholder"),"Title or author");
    await Promise.all([page.waitForNavigation(),page.evaluate(()=>
      document.querySelector("btrix-sd-portal").shadowRoot.querySelector("form").requestSubmit())]);
    assert.equal(page.url(),origin+"/library?kind=ebook&q=A+%26+B");
    await ready(".media-list");
    assert.equal(await read("h1"),"E-books");
    assert.equal(await read("#query","value"),"A & B");
    assert.equal(await read(".service","href"),"https://books.example.test/");
    assert.equal(await read(".media-actions a","href"),origin+"/api/sd/public/media/book/content");
    assert.equal(await read(".media-actions a[download]","href"),origin+"/api/sd/public/media/book/content?download=1");
    const next = await read(".paging a","href");
    assert.equal(next,origin+"/library?kind=ebook&q=A+%26+B&page=2");
    await page.goto(next);
    await ready(".media-list");
    // An EPUB can be read here, even without a download
    assert.equal(await read(".media-actions","childElementCount"),1);
    assert.match(await read(".media-actions a","href"),/\/library\/read\/[^/]+$/);
    assert.equal(await read(".paging a","href"),origin+"/library?kind=ebook&q=A+%26+B");
    await page.goto(origin+"/guide#download");
    await ready(".guide section.active");
    assert.equal(await read(".guide section.active","id"),"download");
    assert.equal(await read("h1"),"Guide");
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
    // the active card is scrolled into view although it is inside a shadow root
    assert.ok(await page.evaluate(()=>window.scrollY>0));
    await page.goto(origin+"/library?kind=ebook&q=missing");
    await ready(".feedback a");
    assert.equal(await read(".feedback a","href"),origin+"/library?kind=ebook");
    await page.goto(origin+"/library?kind=audiobook");
    await ready("audio");
    assert.equal(await read(".service","href"),origin+"/listen/");
    assert.equal(await read("audio","src"),origin+"/api/sd/public/media/audio/content");
    assert.equal(await read("audio","preload"),"none");
    assert.equal(await read("audio","controls"),true);
    assert.equal(await read(".media-actions","childElementCount"),1);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),390);
    await page.evaluate(()=>window.setLocale("zh-Hans"));
    assert.equal(await read("h1"),"有声书");
  } finally {
    await browser.close();
  }
}
json(process.stdin).then(async data=>{
  modules=data;
  await new Promise(resolve=>server.listen(8114,"127.0.0.1",resolve));
  await test();
}).catch(error=>{console.error(error);process.exitCode=1;})
  .finally(()=>server.close());
