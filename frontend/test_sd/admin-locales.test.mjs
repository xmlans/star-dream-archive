import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";

const ts = createRequire(import.meta.url)("typescript");
const read = (name) =>
  readFileSync(new URL("../" + name, import.meta.url), "utf8");

// Lit hashes UTF-16 code units and separates string template parts with U+001E.
function messageId(text) {
  let hash = 14695981039346656037n;
  for (let i = 0; i < text.length; i++) {
    hash = BigInt.asUintN(
      64,
      (hash ^ BigInt(text.charCodeAt(i))) * 1099511628211n,
    );
  }
  return "s" + hash.toString(16).padStart(16, "0");
}

test("Chinese admin translations match Lit runtime IDs and preserve placeholders", () => {
  assert.equal(messageId("Unknown API error"), "s598446c4063cc093");
  assert.equal(messageId("\x1e daily"), "s8265788524ca2260");
  const units = new Map();
  const xml = read("xliff/zh-Hans.xlf");
  for (const match of xml.matchAll(
    /<trans-unit id="([^"]+)"[^>]*>([\s\S]*?)<\/trans-unit>/g,
  )) {
    assert.ok(!units.has(match[1]), "duplicate translation " + match[1]);
    units.set(match[1], match[2]);
  }
  const missing = new Set();
  for (const file of [
    "features/sd/admin-tabs",
    "features/sd/storage-dialog",
    "features/sd/storage-ops-panel",
    "pages/admin/sd-storage",
    "pages/admin/sd-scheduler",
    "pages/admin/sd-nodes",
    "pages/admin/sd-branding",
    "pages/admin/sd-media",
    "pages/admin/sd-settings",
    "pages/sd-portal",
    "features/sd/site-download",
    "features/sd/external-links-editor",
    "features/sd/external-links-list",
  ]) {
    const path = "src/" + file + ".ts";
    const ast = ts.createSourceFile(
      path,
      read(path),
      ts.ScriptTarget.Latest,
      true,
    );
    function visit(node) {
      if (ts.isCallExpression(node) && node.expression.getText(ast) === "msg") {
        const arg = node.arguments[0];
        let parts;
        if (ts.isStringLiteralLike(arg)) {
          parts = [arg.text];
        } else {
          assert.equal(arg.tag.getText(ast), "str");
          parts = [
            arg.template.head.text,
            ...arg.template.templateSpans.map((s) => s.literal.text),
          ];
        }
        const id = messageId(parts.join("\x1e"));
        const target = units
          .get(id)
          ?.match(/<target[^>]*>([\s\S]*?)<\/target>/)?.[1];
        if (!target?.trim()) missing.add(parts.join("…"));
        else {
          const indexes = [...target.matchAll(/<x id="(\d+)"/g)].map((m) =>
            Number(m[1]),
          );
          assert.deepEqual(
            indexes.sort((a, b) => a - b),
            parts.slice(1).map((_, i) => i),
            id,
          );
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(ast);
  }
  assert.equal(missing.size, 0, [...missing].join("\n"));
});
