import { css, html } from "lit";

const paths = {
  book: "M12 6C9 4 6 3 2 4v15c4-1 7 0 10 2 3-2 6-3 10-2V4c-4-1-7 0-10 2v15",
  list: "M4 6h.2M8 6h13M4 12h.2M8 12h13M4 18h.2M8 18h13",
  left: "M15 4l-8 8 8 8",
  right: "M9 4l8 8-8 8",
  headphones: "M3 14v-2a9 9 0 0 1 18 0v2M3 13h4v8H5a2 2 0 0 1-2-2zM21 13h-4v8h2a2 2 0 0 0 2-2z",
  crawl: "M12 4a8 8 0 1 0 0 16 8 8 0 1 0 0-16M12 1v4M12 19v4M1 12h4M19 12h4M4 4l3 3m10 10 3 3M4 20l3-3M17 7l3-3M12 9a3 3 0 1 0 .01 6A3 3 0 0 0 12 9",
  upload: "M12 15V2M7 7l5-5 5 5M3 14v7h18v-7",
  download: "M12 2v13m-5-5 5 5 5-5M3 14v7h18v-7",
  archive: "M2 3h20v5H2zM4 8v13h16V8M9 12h6",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
  collections: "M2 6h8l2 2h10v12H2zM5 3h6l2 2h7",
  pages: "M3 4h18v16H3zM3 9h18M6 6.5h.2M9 6.5h.2M7 13h10M7 16h6",
  bytes: "M3 14 6 4h12l3 10v6H3zM3 14h18M6 17h.2M10 17h.2",
  star: "M12 2l2.9 6.3L22 9l-5.2 4.9 1.4 7.1-6.2-3.5L5.8 21l1.4-7.1L2 9l7.1-.7z",
  plane: "M2 11 22 3l-4 18-7-5-4 3 1-5zM8 14l9-6-6 8",
};

export const symbolIcon = (name: keyof typeof paths) => html`
  <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor"
    stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">
    <path d=${paths[name]} />
  </svg>`;

// Pink and blue meet in the hero and in the three tinted cards. Text stays dark ink.
export const portalStyles = css`
  :host {
    --ink:#1a1633; --muted:#4a4363; --line:#d9cde4; --control:#7a6a94;
    --pink:#a31955; --pink-soft:#ffe1ec; --lilac:#53349a; --lilac-soft:#eee4fb;
    --blue:#1a4f9c; --blue-soft:#dcebff; --card:#fff; --radius:32px;
    display:block; min-width:0; width:100%; color:var(--ink); background:linear-gradient(180deg,#fff5f9,#f2f7ff 900px);
    font-size:16px; line-height:1.6;
  }
  * { box-sizing:border-box }
  h1,h2,h3,p,ul,dl,dd { margin:0 }
  /* The shared base sheet is applied later and resets bare elements, so use :host here. */
  :host h1,:host h2,:host h3 { line-height:1.3; text-wrap:balance }
  :host h1 { font-size:clamp(28px,3.4vw,38px); font-weight:700 }
  :host h2 { font-size:25px; font-weight:700 }
  :host h3 { font-size:20px; font-weight:650 }
  button,select,input { font:inherit; color:inherit; min-width:0 }
  button,select { cursor:pointer }
  :host a { color:var(--blue); text-decoration:none }
  :host a:hover,button.link:hover { text-decoration:underline; text-underline-offset:4px }
  :focus-visible { outline:3px solid var(--blue); outline-offset:3px }
  nav,.heading,.mast,.query,.filters,.telegram,h2 { display:flex; align-items:center }
  nav,.filters { flex-wrap:wrap; gap:12px }
  .wrap,.mast,.hero { width:min(1240px,100% - 48px); margin-inline:auto }
  .wrap { padding-bottom:64px }

  .mast { gap:4px; padding:6px; margin-block:16px; font-size:15px; background:var(--card); border:1px solid var(--line); border-radius:99px }
  .mast a { display:flex; align-items:center; gap:7px; color:var(--ink); padding:9px 16px; border-radius:99px; font-weight:550 }
  .mast a:hover { background:var(--lilac-soft); text-decoration:none }
  .mast a[aria-current=page],.mast a[aria-current=page]:hover { background:var(--ink); color:white }
  .mast svg,.media-actions svg { width:18px; height:18px; flex:none }

  .hero,.band { border-radius:44px; background:var(--sd-band,#efe3fb) }
  .hero { text-align:center; padding:clamp(44px,6vw,76px) 24px clamp(36px,5vw,60px) }
  .hero h1 { font:700 clamp(34px,5vw,58px)/1.2 var(--sd-font-display),var(--sl-font-sans); overflow-wrap:anywhere }
  .hero p { font-size:18px; margin:14px auto 0; white-space:pre-line; max-width:42em; overflow-wrap:anywhere }
  .band { padding:clamp(26px,4vw,44px) }

  .query { max-width:760px; margin:30px auto 0; background:white; padding:6px; border:2px solid var(--control); border-radius:99px }
  .query:focus-within { border-color:var(--blue); box-shadow:0 0 0 3px #1a4f9c33 }
  .query input { border:0; background:transparent; padding:0 16px; flex:1; height:48px; font-size:17px; outline:0 }
  .query input::placeholder,.filters input::placeholder { color:#645b7c; opacity:1 }
  .query select { padding:0 8px 0 14px; border:0; border-radius:99px; background:white; height:44px; font-weight:600 }
  .query select+input { border-left:1px solid var(--line); height:32px }
  .query button,.filters button { display:flex; align-items:center; justify-content:center; gap:8px; border:0; border-radius:99px;
    height:48px; background:var(--pink); color:white; font-weight:650; padding:0 28px; white-space:nowrap; transition:background .15s,transform .15s }
  .query button:active,.filters button:active { transform:scale(.96) }
  .query button:hover,.filters button:hover { background:#7f1041 }
  .query svg { width:20px }
  .band .query { margin:20px 0 0 }
  .prefix { display:inline-flex; gap:9px; align-items:center; margin:14px 0 0 8px; font-size:15px; cursor:pointer }
  .prefix input { width:18px; height:18px; accent-color:var(--pink); margin:0 }
  .telegram { flex-wrap:wrap; justify-content:center; font-size:15px; margin-top:22px; gap:8px }
  .telegram a { color:var(--ink); font-weight:600; padding:4px; text-decoration:underline; text-underline-offset:4px; text-decoration-color:var(--control) }
  .telegram a:hover { text-decoration-color:currentColor }
  .telegram svg { display:inline-block; width:18px; height:18px; margin-inline-end:7px; vertical-align:-3px }

  .tile { display:grid; place-content:center; flex:none; width:52px; height:52px; border-radius:50%; background:var(--tint); color:var(--accent); --tint:var(--pink-soft); --accent:var(--pink) }
  .tile svg { width:25px; height:25px; color:inherit }
  li:nth-child(3n+2)>a .tile,.guide section:nth-child(3n+2) .tile { --tint:var(--lilac-soft); --accent:var(--lilac) }
  li:nth-child(3n)>a .tile,.guide section:nth-child(3n) .tile { --tint:var(--blue-soft); --accent:var(--blue) }
  .newcomers { padding:0 }
  .newcomers ul { list-style:none; padding:0; display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:16px }
  .newcomers li a { display:flex; align-items:center; height:100%; min-height:74px; padding:10px; background:var(--card); border:1px solid var(--line);
    border-radius:38px; color:var(--ink); font-weight:600; transition:border-color .2s,box-shadow .2s,transform .2s }
  .newcomers li a:hover { text-decoration:none; border-color:var(--control); box-shadow:0 14px 30px -12px #7a3f8a59; transform:translateY(-3px) }
  .newcomers li span:last-child { padding:4px 14px; line-height:1.4 }

  .guide { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:20px; margin-top:24px }
  .guide section { display:flex; flex-direction:column; align-items:flex-start; background:var(--card); border:1px solid var(--line);
    border-radius:var(--radius); padding:28px; scroll-margin:24px }
  .guide section.active { border-color:var(--pink); box-shadow:0 0 0 2px var(--pink) }
  .guide h2 { font-size:21px; gap:14px }
  .guide .tile svg { width:24px; height:24px }
  :host .guide ul { list-style:disc; margin:16px 0 20px; padding-left:22px; display:grid; gap:8px; overflow-wrap:anywhere }
  .guide li::marker { color:var(--muted) }
  .guide section>a { margin-top:auto; display:inline-flex; gap:7px; padding:8px 18px; border-radius:99px; background:var(--blue-soft); color:#123c7a; font-size:15px; font-weight:600 }
  .guide section>a:hover { background:#bcd8ff; text-decoration:none }

  .stats-title,.heading { margin:44px 0 18px }
  .stats { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:20px }
  .stats section { border-radius:var(--radius); padding:28px 30px 20px; background:var(--tint); --tint:var(--pink-soft); --accent:var(--pink) }
  .stats section:nth-child(2) { --tint:var(--lilac-soft); --accent:var(--lilac) }
  .stats section:nth-child(3) { --tint:var(--blue-soft); --accent:var(--blue) }
  .stats h3 { font-size:16px; color:var(--accent) }
  .stats dl div { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:9px 0; font-size:15px; overflow-wrap:anywhere }
  .stats dl div+div+div { border-top:1px solid #1a163321 }
  .stats dt { display:flex; align-items:center; gap:9px }
  .stats dt a { color:inherit; text-decoration:underline; text-underline-offset:4px }
  .stats dd { text-align:right; font-weight:600; font-variant-numeric:tabular-nums }
  .stats svg { color:var(--accent); width:18px; height:18px; flex:none }
  .stats dl .total { display:block; padding:8px 0 16px }
  .stats .total svg { display:none }
  .stats .total dt { color:var(--muted) }
  .stats .total dd { text-align:left; font-size:clamp(30px,3.4vw,42px); line-height:1.2; font-weight:700 }

  .heading { justify-content:space-between; flex-wrap:wrap; gap:8px 20px }
  .heading a { font-size:16px; font-weight:600 }
  h2 { gap:10px }
  h2 svg { color:var(--pink); width:24px; height:24px; flex:none }

  .cards { list-style:none; display:grid; grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr)); gap:24px; padding:0 }
  .cards li { min-width:0; overflow-wrap:anywhere }
  .cards a { display:flex; flex-direction:column; height:100%; padding:12px; color:inherit; background:var(--card); border:1px solid var(--line);
    border-radius:var(--radius); transition:border-color .2s,box-shadow .2s,transform .2s }
  .cards a:hover { text-decoration:none; border-color:var(--control); box-shadow:0 14px 30px -12px #7a3f8a59; transform:translateY(-3px) }
  .cards a:hover h3 { text-decoration:underline; text-decoration-thickness:2px; text-underline-offset:5px }
  btrix-collection-thumbnail { display:block; aspect-ratio:16/9; overflow:hidden; border-radius:22px; outline:1px solid #1a16331f; outline-offset:-1px; background:var(--lilac-soft) }
  btrix-collection-thumbnail::part(base) { display:block; width:100%; height:100%; object-fit:cover; border-radius:0 }
  .card-body { display:flex; flex-direction:column; flex:1; gap:8px; padding:18px 14px 12px }
  .cards .org { color:var(--pink); font-size:14px; font-weight:650 }
  .cards p { color:var(--muted); display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:3; overflow:hidden }
  .cards .pages { display:flex; align-items:center; gap:7px; margin-top:auto; padding-top:8px; font-size:14px; color:var(--muted) }
  .cards .pages svg { width:17px; height:17px }
  .cards.lead { grid-template-columns:repeat(var(--cols,3),minmax(0,1fr)) }
  .cards.lead li:first-child { grid-column:1/-1 }
  .cards.lead li:first-child a { display:grid; grid-template-columns:2fr 3fr; align-items:center }
  .cards.lead li:first-child btrix-collection-thumbnail { order:1; height:100% }
  .cards.lead li:first-child .card-body { padding:28px 36px 28px 24px; gap:14px }
  .cards.lead li:first-child h3 { font-size:clamp(24px,3vw,34px) }
  .cards.lead li:first-child p { font-size:18px }
  .cards.lead li:first-child .pages { margin-top:0 }

  .filters { margin:24px 0 0; gap:12px }
  .filters input,.filters select { background:white; border:2px solid var(--control); border-radius:99px; height:48px; padding:0 18px; max-width:100% }
  .filters input { flex:1 1 260px }
  .results { margin:28px 0 16px; font-weight:600; color:var(--muted) }
  .feedback { padding:28px; margin:24px 0; background:var(--card); border:1px solid var(--line); border-radius:var(--radius); color:var(--muted) }
  .link { background:none; border:0; color:var(--blue); font-weight:600; padding:6px 0 }

  .media-list { list-style:none; padding:0; display:grid; grid-template-columns:repeat(auto-fill,minmax(min(440px,100%),1fr)); gap:20px }
  .media-item,article { background:var(--card); border:1px solid var(--line); border-radius:var(--radius); padding:22px }
  .media-item { display:grid; grid-template-columns:84px minmax(0,1fr); grid-template-rows:1fr auto; gap:16px 20px }
  .media-icon { display:grid; place-content:center; justify-items:center; gap:8px; border-radius:24px; min-height:112px; align-self:start;
    background:linear-gradient(150deg,#ffd0e2,#cfe3ff); font-size:13px; font-weight:700 }
  .media-info { overflow-wrap:anywhere }
  .media-info h2 { display:block; font-size:20px }
  .media-info p { font-size:15px; color:var(--muted); margin-top:6px }
  .media-info .description { color:var(--ink); white-space:pre-line }
  .media-actions { grid-column:2; display:flex; align-items:center; gap:10px; flex-wrap:wrap }
  .media-actions a,article a,.paging a { display:inline-flex; align-items:center; gap:7px; min-height:40px; padding:6px 18px; border-radius:99px;
    background:var(--blue-soft); color:#123c7a; font-size:15px; font-weight:600 }
  .media-actions a:hover,article a:hover,.paging a:hover { background:#bcd8ff; text-decoration:none }
  .media-actions:empty { display:none }
  btrix-sd-audio { flex:1 1 260px; min-width:0 }
  .listen-tools { display:flex; align-items:center; flex-wrap:wrap; gap:6px 16px; margin-top:8px; font-size:14px; color:var(--muted) }
  .listen-tools label { display:flex; align-items:center; gap:8px }
  .listen-tools select { padding:4px 10px; border:1px solid var(--control); border-radius:99px; background:var(--card); color:var(--ink) }
  .listen audio { display:block; width:100% }
  .listen small { color:#9c1c1c }
  .paging { margin-top:28px }

  article { margin:14px 0; overflow-wrap:anywhere }
  article time { color:var(--pink); font-size:14px; font-weight:650; font-variant-numeric:tabular-nums }
  article h3 { margin:4px 0 }
  article p { color:var(--muted); font-size:15px; margin-bottom:14px }
  article a { margin:0 8px 6px 0 }

  .years a { padding:8px 16px; border-radius:99px; background:white; border:1px solid var(--line); color:var(--ink); font-weight:600 }
  .years a:hover { background:var(--lilac-soft); text-decoration:none }
  .years a[aria-current=page] { background:var(--ink); border-color:var(--ink); color:white }
  .month { margin:30px 0 }
  .calendar { display:grid; grid-template-columns:repeat(7,minmax(0,1fr)); gap:6px; max-width:640px; text-align:center; margin:16px 0;
    padding:20px; background:var(--card); border:1px solid var(--line); border-radius:var(--radius); font-variant-numeric:tabular-nums }
  .calendar span { padding:8px 0; color:var(--muted) }
  .calendar button { border:0; border-radius:99px; color:white; background:var(--pink); font-weight:650; padding:8px 1px }
  .calendar button:hover { background:#7f1041 }
  .sr { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%) }

  @media(max-width:900px) {
    .stats,.guide { grid-template-columns:minmax(0,1fr); gap:14px }
    .newcomers ul { grid-template-columns:repeat(2,minmax(0,1fr)) }
    .cards.lead { grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr)) }
  }
  @media(max-width:760px) {
    :host { --radius:26px }
    .wrap,.mast,.hero { width:calc(100% - 32px) }
    .mast { flex-wrap:wrap; justify-content:center; padding:6px; margin-block:12px; border-radius:28px }
    .mast a { padding:7px 13px }
    .mast svg { display:none }
    .hero,.band { border-radius:32px }
    .hero { padding-inline:14px }
    .hero p { font-size:16px }
    .telegram { flex-direction:column }
    .telegram span { display:none }
    .query { padding:4px }
    .query input { font-size:16px; padding:0 10px }
    .query select { padding:0 0 0 8px; max-width:88px }
    .query button { padding:0 15px }
    .query button span { display:none }
    .stats-title,.heading { margin:34px 0 14px }
    .newcomers ul { grid-template-columns:minmax(0,1fr); gap:10px }
    .newcomers li a { min-height:66px; padding:7px }
    .guide section { padding:22px }
    :host h2 { font-size:22px }
    .cards.lead li:first-child a { display:flex; align-items:stretch }
    .cards.lead li:first-child btrix-collection-thumbnail { order:0; height:auto }
    .cards.lead li:first-child .card-body { padding:18px 14px 12px; gap:8px }
    .cards.lead li:first-child p { font-size:16px }
    .filters select { flex:1 1 130px }
    .media-item { grid-template-columns:64px minmax(0,1fr); padding:18px; gap:14px }
    .media-icon { min-height:86px }
    .media-actions { grid-column:1/-1 }
    .calendar { padding:12px; gap:3px; font-size:14px }
  }
  @media(prefers-reduced-motion:reduce) { * { transition:none!important; transform:none!important } }
`;
