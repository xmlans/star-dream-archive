import assert from "node:assert/strict";
import { test } from "node:test";

import {
  formatClock,
  loadProgress,
  loadRate,
  loadReaderSettings,
  resumeTime,
  saveProgress,
  saveRate,
  saveReaderSettings,
} from "../src/features/sd/media-progress.ts";
import {
  MediaUploadError,
  replacementFormats,
  titleFromFilename,
  uploadMedia,
  type MediaTransport,
  type MediaUploadStatus,
} from "../src/features/sd/media-upload.ts";

const FILE = new Blob(["ID3" + "x".repeat(22)]);
const RECEIPT = { id: "f1", existing: false, page: 1 };

function server(failures: Record<string, unknown[]> = {}) {
  const calls: string[] = [];
  const parts = new Map<string, string>();
  let checks = 0;
  const status = (
    state: MediaUploadStatus["state"],
    extra: Partial<MediaUploadStatus> = {},
  ): MediaUploadStatus => ({
    id: "u1",
    state,
    partSize: 10,
    parts: 3,
    received: [],
    error: null,
    file: null,
    ...extra,
  });
  const step = (name: string) => {
    calls.push(name);
    const failure = failures[name]?.shift();
    if (failure) throw failure;
  };
  const transport: MediaTransport = {
    json: async <T>(method: string, path: string, body?: unknown) => {
      const name = `${method} ${path.replace("/sd/media/o1/uploads", "")}`;
      step(name);
      if (name === "POST ") {
        calls.push(JSON.stringify(body));
        return status("open") as T;
      }
      if (name === "GET /u1" && ++checks === 2) {
        return status("done", { file: RECEIPT }) as T;
      }
      return status("finishing") as T;
    },
    part: async (path, data, onProgress) => {
      const name = `PUT ${path.split("/").pop()}`;
      step(name);
      onProgress(data.size + 5);
      parts.set(name, await data.text());
    },
  };
  return { calls, parts, transport };
}

async function run(
  transport: MediaTransport,
  { signal = new AbortController().signal, replaces = "" } = {},
) {
  const sent: number[] = [];
  const waits: number[] = [];
  const receipt = await uploadMedia(
    {
      file: FILE,
      format: "mp3",
      orgId: "o1",
      replaces: replaces || undefined,
      signal,
      onProgress: (value) => sent.push(value),
    },
    transport,
    async (ms) => {
      waits.push(ms);
    },
  );
  return { receipt, sent, waits };
}

test("a file is sent in order, in parts, with progress", async () => {
  const { calls, parts, transport } = server();
  const { receipt, sent } = await run(transport, { replaces: "old" });
  assert.deepEqual(receipt, RECEIPT);
  assert.deepEqual(calls, [
    "POST ",
    '{"format":"mp3","size":25,"replaces":"old"}',
    "PUT 1",
    "PUT 2",
    "PUT 3",
    "POST /u1/complete",
    "GET /u1",
    "GET /u1",
  ]);
  assert.equal([...parts.values()].join(""), await FILE.text());
  // Request headers never push the progress past the end of a part
  assert.deepEqual(sent, [10, 10, 20, 20, 25, 25]);
});

test("a lost connection is tried again, a refusal is not", async () => {
  const lost = () => new MediaUploadError("network");
  const flaky = server({
    "PUT 2": [lost(), new MediaUploadError("storage_unavailable", 503)],
    "GET /u1": [lost()],
  });
  const { receipt, waits } = await run(flaky.transport);
  assert.deepEqual(receipt, RECEIPT);
  assert.equal(flaky.calls.filter((name) => name === "PUT 2").length, 3);
  assert.deepEqual(waits.slice(0, 2), [1000, 3000]);

  const refused = server({
    "PUT 1": [new MediaUploadError("invalid_media", 400)],
  });
  await assert.rejects(run(refused.transport), { code: "invalid_media" });
  assert.deepEqual(refused.calls.slice(-2), ["PUT 1", "DELETE /u1"]);

  const dead = server({ "PUT 1": Array.from({ length: 9 }, lost) });
  await assert.rejects(run(dead.transport), { code: "network" });
  assert.equal(dead.calls.filter((name) => name === "PUT 1").length, 5);
});

test("cancelling stops and cleans up", async () => {
  const abort = new AbortController();
  const { calls, transport } = server();
  const { part } = transport;
  transport.part = async (...args) => {
    await part(...args);
    abort.abort();
  };
  await assert.rejects(run(transport, { signal: abort.signal }));
  assert.deepEqual(calls.slice(-2), ["PUT 1", "DELETE /u1"]);
});

test("a failed check reports its reason", async () => {
  const { transport } = server();
  const { json } = transport;
  transport.json = async <T>(method: string, path: string, body?: unknown) => {
    const status = await json<MediaUploadStatus>(method, path, body);
    return (
      method === "GET"
        ? { ...status, state: "failed", error: "duplicate_media" }
        : status
    ) as T;
  };
  await assert.rejects(run(transport), { code: "duplicate_media" });
});

test("titles and replacement formats come from the file", () => {
  assert.equal(titleFromFilename("The_Sea__Wolf.v2.epub"), "The Sea Wolf.v2");
  assert.equal(titleFromFilename(".epub"), ".epub");
  assert.equal(titleFromFilename("星".repeat(400) + ".pdf").length, 300);
  assert.deepEqual(replacementFormats({ kind: "ebook" }), ["pdf", "epub"]);
  assert.deepEqual(replacementFormats({ kind: "audiobook" }), ["mp3", "m4b"]);
});

function memory(initial: Record<string, string> = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, value),
  };
}

test("progress is remembered per title, and the oldest is forgotten", () => {
  const store = memory();
  for (let i = 0; i < 205; i++) saveProgress(`b${i}`, { time: i }, store, i);
  assert.equal(loadProgress("b4", store), null);
  assert.equal(loadProgress("b5", store)?.time, 5);
  saveProgress("b5", { place: "epubcfi(/6/4)" }, store, 900);
  assert.deepEqual(loadProgress("b5", store), {
    place: "epubcfi(/6/4)",
    at: 900,
  });
  assert.equal(loadProgress("constructor", store), null);
});

test("damaged or blocked storage is ignored", () => {
  for (const text of ["{", "[]", "7", "null"]) {
    const store = memory({
      "sd.media.progress": text,
      "sd.media.rate": text,
      "sd.reader": text,
    });
    assert.equal(loadProgress("a", store), null);
    assert.equal(loadRate(store), 1);
    assert.deepEqual(loadReaderSettings(store), { size: 100, theme: "light" });
  }
  const blocked = {
    getItem: () => {
      throw new Error("blocked");
    },
    setItem: () => {
      throw new Error("full");
    },
  };
  assert.equal(loadProgress("a", blocked), null);
  saveProgress("a", { time: 20 }, blocked);
});

test("listening goes on from a useful place only", () => {
  const at = (time: number) => ({ at: 0, time });
  assert.equal(resumeTime(at(300), 1000), 300);
  assert.equal(resumeTime(at(4), 1000), 0);
  assert.equal(resumeTime(at(990), 1000), 0);
  assert.equal(resumeTime(at(300), 200), 0);
  assert.equal(resumeTime(at(300), NaN), 0);
  assert.equal(resumeTime(null, 1000), 0);
  assert.equal(formatClock(65), "1:05");
  assert.equal(formatClock(3 * 3600 + 62), "3:01:02");
});

test("speed and reader settings stay within their limits", () => {
  const store = memory();
  saveRate(1.5, store);
  assert.equal(loadRate(store), 1.5);
  saveRate(9, store);
  assert.equal(loadRate(store), 1);
  saveReaderSettings({ size: 900, theme: "dark" }, store);
  assert.deepEqual(loadReaderSettings(store), { size: 200, theme: "dark" });
});
