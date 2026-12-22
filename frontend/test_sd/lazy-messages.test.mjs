import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";

const ts = createRequire(import.meta.url)("typescript");

// Run a source file without a DOM: its imports are replaced by `modules`.
function load(name, modules) {
  const source = readFileSync(
    new URL("../src/" + name, import.meta.url),
    "utf8",
  );
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const exports = {};
  new Function("exports", "require", outputText)(exports, (id) => modules[id]);
  return exports;
}

test("shared texts follow a language that loads after import", () => {
  const localize = { activeLanguage: "en" };
  const chinese = {
    "pages.plural.one": "页",
    "pages.plural.other": "页",
    Copied: "已复制",
    "Total Pages": "页面总数",
  };
  const modules = {
    "@lit/localize": {
      msg: (text, options) =>
        (localize.activeLanguage === "zh-Hans" &&
          chinese[options?.id ?? text]) ||
        text,
    },
    "./localize": { __esModule: true, default: localize },
  };
  const { pluralOf } = load("utils/pluralize.ts", modules);
  const { ClipboardController } = load("controllers/clipboard.ts", modules);
  const { metadata } = load("strings/collections/metadata.ts", modules);

  assert.equal(pluralOf("pages", 1), "page");
  assert.equal(pluralOf("pages", 5), "pages");

  localize.activeLanguage = "zh-Hans";
  assert.equal(pluralOf("pages", 1), "页");
  assert.equal(pluralOf("pages", 5), "页");
  assert.equal(ClipboardController.text.copied, "已复制");
  assert.equal(metadata.pageCount, "页面总数");

  localize.activeLanguage = "en";
  assert.equal(pluralOf("pages", 5), "pages");
});
