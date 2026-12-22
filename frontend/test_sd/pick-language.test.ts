import assert from "node:assert/strict";
import { test } from "node:test";

import { pickLanguage } from "../src/utils/pick-language.ts";

const available = ["de", "en", "es", "fr", "pt", "sv", "zh-Hans"];
const pick = (...requested: string[]) =>
  pickLanguage(requested, available, "en");

test("browser language decides between Chinese and English", () => {
  for (const lang of ["zh", "zh-CN", "zh-SG", "zh-TW", "zh-HK", "zh-Hant-TW"]) {
    assert.equal(pick(lang), "zh-Hans", lang);
    assert.equal(pick(lang, "en"), "zh-Hans", lang + ", en");
  }
  assert.equal(pick("en-US", "en", "zh-CN"), "en");
  assert.equal(pick("en-GB"), "en");
});

test("unknown languages fall through to the next choice, then English", () => {
  assert.equal(pick("ja", "zh-CN", "en"), "zh-Hans");
  assert.equal(pick("ja"), "en");
  assert.equal(pick(), "en");
});
