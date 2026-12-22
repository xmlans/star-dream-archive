import assert from "node:assert/strict";
import { test } from "node:test";

import {
  CoverImageError,
  fitCover,
  prepareCover,
} from "../src/features/sd/cover-image.ts";

test("large covers are scaled down and small ones stay as they are", () => {
  assert.deepEqual(fitCover(4000, 3000), [1600, 1200]);
  assert.deepEqual(fitCover(3000, 4000), [1200, 1600]);
  assert.deepEqual(fitCover(640, 360), [640, 360]);
  assert.deepEqual(fitCover(20000, 3), [1600, 1]);
});

test("files that browsers can't show as a cover are refused", async () => {
  for (const type of ["image/svg+xml", "text/html", "image/heic", ""]) {
    await assert.rejects(
      prepareCover(new File(["x"], "x", { type })),
      CoverImageError,
    );
  }
});
