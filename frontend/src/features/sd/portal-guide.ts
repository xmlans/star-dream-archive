import { msg } from "@lit/localize";

import { TELEGRAM_DIRECT_URL } from "./branding-helpers";
import type { symbolIcon } from "./portal-design";

export type GuideTopic = {
  id: string;
  icon: Parameters<typeof symbolIcon>[0];
  title: string;
  steps: string[];
  link: { href: string; label: string };
};

/** Read inside `render()` so the text follows the active language. */
export const guideTopics = (): GuideTopic[] => [
  {
    id: "find",
    icon: "search",
    title: msg("How do I find an old web page?"),
    steps: [
      msg(
        "Enter the full address, such as https://example.com/, in the web search. You will see every copy saved here.",
      ),
      msg("If you don't know the address, enter words from the page title."),
      msg(
        "To list other pages under the same address, tick “Include URLs with this prefix” on the search page.",
      ),
      msg("If nothing is found, that page isn't in a public collection here."),
    ],
    link: { href: "/search", label: msg("Search web pages") },
  },
  {
    id: "open",
    icon: "pages",
    title: msg("How do I open a saved copy?"),
    steps: [
      msg(
        "Search for an address to see a calendar. Highlighted days have saved copies, and the number in brackets says how many.",
      ),
      msg("Select a day, then select Replay to see the page as it was saved."),
      msg(
        "Some videos, sign-in pages and content that loads while you scroll may be missing.",
      ),
    ],
    link: { href: "/search", label: msg("Search web pages") },
  },
  {
    id: "collections",
    icon: "collections",
    title: msg("What are collections?"),
    steps: [
      msg("A collection is a group of saved pages, usually about one subject."),
      msg(
        "Open a collection to browse its pages, or search them by address, title or text.",
      ),
      msg(
        "“About This Collection” shows the description and any other download links.",
      ),
    ],
    link: { href: "/collections", label: msg("Browse collections") },
  },
  {
    id: "read",
    icon: "book",
    title: msg("How do I read books or listen to audiobooks?"),
    steps: [
      msg(
        "PDF and EPUB books open in your browser. Audiobooks play on the page.",
      ),
      msg("This browser remembers where you stopped reading or listening."),
      msg(
        "You will only see a download button when the publisher allows downloads.",
      ),
    ],
    link: { href: "/library?kind=ebook", label: msg("Browse e-books") },
  },
  {
    id: "download",
    icon: "download",
    title: msg("How do I download saved pages?"),
    steps: [
      msg(
        "Open a collection and select the cloud icon at the top to download all of it. Some collections don't allow downloads.",
      ),
      msg(
        "To save one site, open one of its pages in the collection and select “Download site as WACZ”.",
      ),
      msg(
        "WACZ is a web archive file. Open it at replayweb.page in your browser.",
      ),
    ],
    link: {
      href: "https://replayweb.page/",
      label: msg("Open ReplayWeb.page"),
    },
  },
  {
    id: "request",
    icon: "plane",
    title: msg("How do I request an archive?"),
    steps: [
      msg("Send us the web address on Telegram."),
      msg(
        "You don't need an account to search, browse or download. Accounts are for the people who run this archive.",
      ),
    ],
    link: {
      href: TELEGRAM_DIRECT_URL,
      label: msg("Request an archive"),
    },
  },
];
