import { msg } from "@lit/localize";

// Getters, so the text follows the current language
export const metadata = {
  get dateLatest() {
    return msg("Collection Period");
  },
  get uniquePageCount() {
    return msg("Unique Pages in Collection");
  },
  get pageCount() {
    return msg("Total Pages");
  },
  get totalSize() {
    return msg("Collection Size");
  },
  get topPageHosts() {
    return msg("Top Page Hostnames");
  },
};
