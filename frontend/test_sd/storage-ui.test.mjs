// Run component request handlers without a browser or live API. Lit rendering
// and Shoelace events still need a separate browser integration test.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import * as forms from "../src/features/sd/storage-form.ts";

const ts = createRequire(import.meta.url)("typescript");
const noop = () => {};
class Element extends EventTarget {
  api = { fetch: () => assert.fail("unexpected API request") };
  notify = { toast: noop };
  isConnected = true;
  disconnectedCallback() {}
}
const modules = {
  "@/classes/BtrixElement": { BtrixElement: Element },
  "@/decorators/needLogin": { __esModule: true, default: noop },
  "@/features/sd/storage-form": forms,
  "@/features/sd/admin-tabs": {},
  "@/features/sd/storage-dialog": {},
  "@/features/sd/storage-ops-panel": {},
  "@/utils/api": { isApiError: () => false },
  "@lit/localize": { localized: () => noop, msg: (s) => s, str: String.raw },
  "lit/decorators.js": {
    customElement: () => noop,
    state: () => noop,
    property: () => noop,
  },
  lit: { html: (strings, ...values) => ({ strings, values }) },
};
const source = (file) =>
  readFileSync(new URL("../src/" + file + ".ts", import.meta.url), "utf8");

function component(file) {
  const { diagnostics, outputText } = ts.transpileModule(source(file), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2021,
      experimentalDecorators: true,
      useDefineForClassFields: false,
    },
    reportDiagnostics: true,
  });
  assert.deepEqual(diagnostics, []);
  const exports = {};
  runInNewContext(
    outputText,
    {
      exports,
      CustomEvent,
      URLSearchParams,
      AbortController,
      Error,
      document: { hidden: false, removeEventListener: noop },
      window: { setTimeout: () => 1, clearTimeout: noop },
      require: (name) => {
        assert.ok(Object.hasOwn(modules, name), name);
        return modules[name];
      },
    },
    { filename: file },
  );
  return exports;
}
const { SdStoragePage } = component("pages/admin/sd-storage");
const { SdStorageOpsPanel } = component("features/sd/storage-ops-panel");
const { SdStorageDialog } = component("features/sd/storage-dialog");
const submit = { preventDefault: noop };

test("switching organizations A-B-A ignores both older responses", async () => {
  const page = new SdStoragePage();
  const requests = [];
  page.api.fetch = () => {
    const r = Promise.withResolvers();
    requests.push(r);
    return r.promise;
  };
  const pending = ["a", "b", "a"].map((id) => {
    page.selectedOrgId = id;
    return page.fetchOrgPolicy(id);
  });
  requests[1].resolve({ mode: "pool" });
  await pending[1];
  assert.equal(page.isLoadingPolicy, true);
  requests[2].resolve({ mode: "pinned", storageId: "new" });
  await pending[2];
  requests[0].resolve({ mode: "pinned", storageId: "old" });
  await pending[0];
  assert.equal(page.policyStorageId, "new");
});

test("a failed policy load cannot save the previous organization's policy", async () => {
  const page = new SdStoragePage();
  page.selectedOrgId = "new";
  page.policyMode = "pinned";
  page.policyStorageId = "old";
  const calls = [];
  page.api.fetch = async (path, options) => {
    calls.push(options?.method || "GET");
    throw new Error("unavailable");
  };
  await page.fetchOrgPolicy("new");
  await page.onSavePolicy(submit);
  assert.deepEqual(calls, ["GET"]);
  assert.equal(page.policyStorageId, "");
});

test("organization choices include subsequent pages", async () => {
  const page = new SdStoragePage();
  page.selectedOrgId = "a";
  page.api.fetch = async (path) => {
    const n = Number(
      new URL(path, "http://localhost").searchParams.get("page") || 1,
    );
    return {
      page: n,
      pageSize: 1,
      total: 2,
      items: [{ id: n === 1 ? "a" : "b" }],
    };
  };
  await page.fetchOrgs();
  assert.deepEqual(
    Array.from(page.orgs, (org) => org.id),
    ["a", "b"],
  );
});

test("late poll cannot overwrite a newer filter or rearm after disconnect", async () => {
  const panel = new SdStorageOpsPanel();
  const old = Promise.withResolvers();
  panel.api.fetch = () => old.promise;
  const pending = panel.fetchOps({ silent: true });
  panel.filterState = "complete";
  panel.api.fetch = async () => ({ items: [{ state: "complete" }] });
  await panel.fetchOps();
  old.resolve({ items: [{ state: "running" }] });
  await pending;
  assert.equal(panel.opsData.items[0].state, "complete");
  const last = Promise.withResolvers();
  panel.api.fetch = () => last.promise;
  const loading = panel.fetchOps();
  panel.disconnectedCallback();
  last.resolve({ items: [{ state: "running" }] });
  await loading;
  assert.equal(panel.pollTimer, null);
});

test("a transient polling error schedules another attempt", async () => {
  const panel = new SdStorageOpsPanel();
  panel.opsData = { items: [{ state: "running" }] };
  panel.api.fetch = async () => {
    throw new Error("temporary");
  };
  await panel.fetchOps({ silent: true });
  assert.notEqual(panel.pollTimer, null);
});

test("failed check results stay scoped to their bucket", async () => {
  const panel = new SdStorageOpsPanel();
  panel.failedChecksDrawerOpen = true;
  panel.failedChecksStorageId = "a";
  const old = Promise.withResolvers();
  panel.api.fetch = () => old.promise;
  const pending = panel.fetchFailedChecks();
  panel.failedChecksStorageId = "b";
  panel.api.fetch = async () => ({ items: [{ storageId: "b" }] });
  await panel.fetchFailedChecks();
  old.resolve({ items: [{ storageId: "a" }] });
  await pending;
  assert.equal(panel.failedChecksData.items[0].storageId, "b");
});

test("a failed target is never preselected or submitted", async () => {
  const panel = new SdStorageOpsPanel();
  panel.storages = ["src", "failed", "good"].map((id) => ({
    id,
    role: "pool",
    status: "active",
    health: id === "failed" ? "failed" : "ok",
  }));
  panel.willUpdate(new Map([["storages", []]]));
  assert.notEqual(panel.migrateTarget, "failed");
  panel.migrateSource = "src";
  panel.migrateTarget = "failed";
  let sent = false;
  panel.api.fetch = async () => {
    sent = true;
  };
  await panel.onStartMigration(submit);
  assert.equal(sent, false);
});

test("closing a dialog clears credentials and ignores late probe results", async () => {
  const dialog = new SdStorageDialog();
  dialog.open = true;
  Object.assign(dialog.form, {
    endpointUrl: "https://example.invalid",
    bucket: "example",
    accessKey: "a",
    secretKey: "b",
  });
  const probe = Promise.withResolvers();
  dialog.api.fetch = () => probe.promise;
  const pending = dialog.onTestConnection();
  dialog.open = false;
  dialog.willUpdate(new Map([["open", true]]));
  probe.resolve({ ok: true, steps: [] });
  await pending;
  assert.equal(dialog.form.secretKey, "");
  assert.equal(dialog.form.accessKey, "");
  assert.equal(dialog.probeResult, null);
});

test("failed checks distinguish an unavailable API from an empty success", async () => {
  const panel = new SdStorageOpsPanel();
  panel.failedChecksDrawerOpen = true;
  panel.failedChecksStorageId = "a";
  panel.api.fetch = async () => {
    throw new Error("unavailable");
  };
  await panel.fetchFailedChecks();
  assert.equal(panel.failedChecksError, "unavailable");
  panel.api.fetch = async () => ({ items: [], total: 0 });
  await panel.fetchFailedChecks();
  assert.equal(panel.failedChecksError, null);
  assert.equal(panel.failedChecksData.total, 0);
});

test("removing a selected source cannot redirect a migration to another bucket", () => {
  const panel = new SdStorageOpsPanel();
  panel.migrateSource = "deleted";
  panel.migrateTarget = "new";
  panel.storages = ["other", "new"].map((id) => ({
    id,
    role: "pool",
    status: "active",
    health: "ok",
  }));
  panel.willUpdate(new Map([["storages", []]]));
  assert.equal(panel.migrateSource, "");
  assert.equal(panel.migrateTarget, "");
});

test("submitting twice queues one migration and makes it visible under a previous filter", async () => {
  const panel = new SdStorageOpsPanel();
  panel.storages = ["src", "dst"].map((id) => ({
    id,
    role: "pool",
    status: "active",
    health: "ok",
  }));
  panel.migrateSource = "src";
  panel.migrateTarget = "dst";
  panel.migrateDeleteDays = "0";
  panel.filterState = "failed";
  panel.filterStorageId = "other";
  const requests = [];
  panel.api.fetch = async (path, options) => {
    requests.push([path, options]);
    return options?.method === "POST" ? { id: "new" } : { items: [] };
  };
  await Promise.all([
    panel.onStartMigration(submit),
    panel.onStartMigration(submit),
  ]);
  assert.equal(requests.length, 2);
  assert.equal(JSON.parse(requests[0][1].body).deleteSourceAfterDays, 0);
  assert.equal(requests[1][0], "/sd/storage-ops?page=1&pageSize=20");
});

test("an unsafe quota cannot be rounded silently when creating a bucket", () => {
  const dialog = new SdStorageDialog();
  const form = {
    ...dialog.form,
    name: "data",
    endpointUrl: "https://example.invalid",
    bucket: "example",
    accessKey: "a",
    secretKey: "b",
    quotaBytes: 2 ** 53,
  };
  assert.throws(() => forms.buildStorageCreate(form), /storage_invalid_quota/);
  assert.ok(
    forms.storageValidationErrors(form).includes("storage_invalid_quota"),
  );
});
