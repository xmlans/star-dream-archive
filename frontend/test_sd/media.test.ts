import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  buildLibraryLinksUpdate,
  buildPublicationPayload,
  inferMediaFormatFromFilename,
  parseAuthorsText,
  validateLibraryLink,
  validatePublicationForm,
} from "../src/features/sd/media-helpers.ts";

describe("validateLibraryLink / buildLibraryLinksUpdate", () => {
  it("accepts blank, relative path, and clean https URLs", () => {
    assert.equal(validateLibraryLink(""), null);
    assert.equal(validateLibraryLink("  /books/ "), null);
    assert.equal(validateLibraryLink("https://books.example.test/"), null);
    assert.deepEqual(
      buildLibraryLinksUpdate(" https://books.example.test/ ", " /listen/ "),
      {
        ebook: "https://books.example.test/",
        audiobook: "/listen/",
      },
    );
    assert.deepEqual(buildLibraryLinksUpdate(" ", ""), {
      ebook: null,
      audiobook: null,
    });
  });

  it("rejects http, protocol-relative, credentials, query, hash, and control chars", () => {
    for (const bad of [
      "http://books.example.test/",
      "//other.test/books",
      "https://user@books.example.test/",
      "https://books.example.test/?token=1",
      "https://books.example.test/#top",
      "/\\other.test",
      "/bad\npath",
      "https://books.example.test:0/",
    ]) {
      assert.equal(validateLibraryLink(bad), "invalid_library_url", bad);
    }
    assert.throws(
      () => buildLibraryLinksUpdate("http://insecure.example/", ""),
      /invalid_library_url/,
    );
  });
});

describe("inferMediaFormatFromFilename", () => {
  it("maps supported extensions case-insensitively and rejects others", () => {
    assert.equal(inferMediaFormatFromFilename("novel.PDF"), "pdf");
    assert.equal(inferMediaFormatFromFilename("guide.epub"), "epub");
    assert.equal(inferMediaFormatFromFilename("chapter.Mp3"), "mp3");
    assert.equal(inferMediaFormatFromFilename("book.m4b"), "m4b");
    assert.equal(inferMediaFormatFromFilename("track.flac"), null);
    assert.equal(inferMediaFormatFromFilename("notes.txt"), null);
  });
});

describe("parseAuthorsText / buildPublicationPayload", () => {
  it("splits comma/newline lists, trims, and deduplicates", () => {
    assert.deepEqual(parseAuthorsText(" Alice, Bob\nAlice ,  张三 "), [
      "Alice",
      "Bob",
      "张三",
    ]);
  });

  it("validates limits and builds strict publication payload", () => {
    assert.deepEqual(
      validatePublicationForm({
        title: " ",
        authorsText: "",
        description: "",
        public: false,
        allowDownload: false,
      }),
      ["invalid_title"],
    );
    const tooMany = Array.from({ length: 33 }, (_, i) => `A${i}`).join(", ");
    assert.deepEqual(
      validatePublicationForm({
        title: "Book",
        authorsText: tooMany,
        description: "desc",
        public: true,
        allowDownload: true,
      }),
      ["too_many_authors"],
    );
    assert.deepEqual(
      buildPublicationPayload({
        title: " 星梦书库 ",
        authorsText: "Lee, 张三",
        description: " Sample ",
        public: true,
        allowDownload: false,
      }),
      {
        title: "星梦书库",
        authors: ["Lee", "张三"],
        description: "Sample",
        public: true,
        allowDownload: false,
      },
    );
  });
});
