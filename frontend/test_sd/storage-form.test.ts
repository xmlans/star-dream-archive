import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    buildOrgStoragePolicy,
    buildStorageCreate,
    buildStorageOpCreate,
    buildStorageTest,
    buildStorageUpdate,
    computeUsagePercent,
    formatBytes,
    formatStorageBytes,
    makeStorageEditForm,
    normalizeAccessEndpointUrl,
    storageValidationErrors,
    summarizeCapacity,
    type OrgStoragePolicyMode,
    type StorageEditForm,
    type StorageEditValues,
    type StorageOpCreateInput,
} from "../src/features/sd/storage-form.ts";

function makeBaseValues(overrides: Partial<StorageEditValues> = {}): StorageEditValues {
    return {
        name: "Primary R2",
        provider: "r2",
        endpointUrl: "https://account.r2.cloudflarestorage.com/",
        bucket: "archive-bucket",
        prefix: "org/",
        region: "auto",
        accessEndpointUrl: null,
        accessAddressingStyle: "virtual",
        role: "pool",
        status: "active",
        quotaBytes: 1024 * 1024 * 1024,
        priority: 10,
        weight: 20,
        ...overrides,
    };
}

describe("makeStorageEditForm", () => {
    it("copies editable fields and initializes blank credentials", () => {
        const values = makeBaseValues({ accessEndpointUrl: "https://cdn.example.com/" });
        const form = makeStorageEditForm(values);

        assert.deepEqual(form, {
            ...values,
            accessKey: "",
            secretKey: "",
        });
    });

    it("never prefills accessKey or secretKey even when extra credential or masked fields exist on input", () => {
        const apiLikePayload = {
            ...makeBaseValues(),
            id: "r2-primary",
            accessKeyMasked: "AKIA****1234",
            secretKeyMasked: "****5678",
            accessKey: "LEAKED_ACCESS_KEY",
            secretKey: "LEAKED_SECRET_KEY",
            locked: true,
        };

        const form = makeStorageEditForm(apiLikePayload as StorageEditValues);

        assert.equal(form.accessKey, "");
        assert.equal(form.secretKey, "");
        assert.equal("accessKeyMasked" in form, false);
        assert.equal("secretKeyMasked" in form, false);
    });
});

describe("buildStorageUpdate", () => {
    it("returns an empty object when nothing changed (unlocked and locked)", () => {
        const original = makeBaseValues();
        const form = makeStorageEditForm(original);

        assert.deepEqual(buildStorageUpdate(original, form, false), {});
        assert.deepEqual(buildStorageUpdate(original, form, true), {});
    });

    it("omits unchanged fields and blank credentials", () => {
        const original = makeBaseValues();
        const form: StorageEditForm = {
            ...makeStorageEditForm(original),
            name: "Renamed Bucket",
            accessKey: "",
            secretKey: "",
        };

        assert.deepEqual(buildStorageUpdate(original, form, false), {
            name: "Renamed Bucket",
        });
    });

    it("allows editing mutable metadata and rotating keys even when locked = true", () => {
        const original = makeBaseValues();
        const cases: Array<{
            label: string;
            patch: Partial<StorageEditForm>;
            expected: Partial<StorageEditForm>;
        }> = [
            { label: "name", patch: { name: "Updated Name" }, expected: { name: "Updated Name" } },
            { label: "provider", patch: { provider: "s3" }, expected: { provider: "s3" } },
            { label: "region", patch: { region: "us-east-1" }, expected: { region: "us-east-1" } },
            {
                label: "accessEndpointUrl",
                patch: { accessEndpointUrl: "https://cdn.example.com/" },
                expected: { accessEndpointUrl: "https://cdn.example.com/" },
            },
            {
                label: "accessAddressingStyle",
                patch: { accessAddressingStyle: "path" },
                expected: { accessAddressingStyle: "path" },
            },
            { label: "role", patch: { role: "replica" }, expected: { role: "replica" } },
            { label: "status", patch: { status: "readonly" }, expected: { status: "readonly" } },
            { label: "quotaBytes", patch: { quotaBytes: 0 }, expected: { quotaBytes: 0 } },
            { label: "priority", patch: { priority: -5 }, expected: { priority: -5 } },
            { label: "weight", patch: { weight: 50 }, expected: { weight: 50 } },
            { label: "accessKey", patch: { accessKey: "NEW_AK" }, expected: { accessKey: "NEW_AK" } },
            { label: "secretKey", patch: { secretKey: "NEW_SK" }, expected: { secretKey: "NEW_SK" } },
            {
                label: "both keys",
                patch: { accessKey: "NEW_AK", secretKey: "NEW_SK" },
                expected: { accessKey: "NEW_AK", secretKey: "NEW_SK" },
            },
        ];

        for (const tc of cases) {
            const form: StorageEditForm = {
                ...makeStorageEditForm(original),
                ...tc.patch,
            };
            assert.deepEqual(buildStorageUpdate(original, form, true), tc.expected, tc.label);
        }
    });

    it('throws "storage_locked_field" when locked = true and endpointUrl, bucket, or prefix changes', () => {
        const original = makeBaseValues();
        const lockedCases: Array<{ label: string; patch: Partial<StorageEditForm> }> = [
            { label: "endpointUrl", patch: { endpointUrl: "https://other.r2.cloudflarestorage.com/" } },
            { label: "bucket", patch: { bucket: "other-bucket" } },
            { label: "prefix", patch: { prefix: "other/" } },
        ];

        for (const tc of lockedCases) {
            const form: StorageEditForm = {
                ...makeStorageEditForm(original),
                ...tc.patch,
            };
            assert.throws(
                () => buildStorageUpdate(original, form, true),
                (err: unknown) => err instanceof Error && err.message === "storage_locked_field",
                tc.label,
            );
        }
    });

    it("allows changing endpointUrl, bucket, and prefix when locked = false", () => {
        const original = makeBaseValues();
        const form: StorageEditForm = {
            ...makeStorageEditForm(original),
            endpointUrl: "https://s3.us-west-2.amazonaws.com/",
            bucket: "unlocked-bucket",
            prefix: "v2/",
        };

        assert.deepEqual(buildStorageUpdate(original, form, false), {
            endpointUrl: "https://s3.us-west-2.amazonaws.com/",
            bucket: "unlocked-bucket",
            prefix: "v2/",
        });
    });

    it("normalizes accessEndpointUrl empty string vs null cleanly", () => {
        const withoutAccessEndpoint = makeBaseValues({ accessEndpointUrl: null });
        const formWithEmptyString: StorageEditForm = {
            ...makeStorageEditForm(withoutAccessEndpoint),
            accessEndpointUrl: "",
        };
        assert.deepEqual(buildStorageUpdate(withoutAccessEndpoint, formWithEmptyString, false), {});

        const withAccessEndpoint = makeBaseValues({ accessEndpointUrl: "https://cdn.example.com/" });
        const clearedForm: StorageEditForm = {
            ...makeStorageEditForm(withAccessEndpoint),
            accessEndpointUrl: "",
        };
        assert.deepEqual(buildStorageUpdate(withAccessEndpoint, clearedForm, false), {
            accessEndpointUrl: null,
        });
    });

    it("rejects blank required fields, whitespace credentials, and invalid numeric fields", () => {
        const original = makeBaseValues();
        const errorCases: Array<{
            label: string;
            patch: Partial<StorageEditForm>;
            expectedCode: string;
        }> = [
            { label: "blank name", patch: { name: "   " }, expectedCode: "storage_name_required" },
            { label: "blank endpoint", patch: { endpointUrl: "  " }, expectedCode: "storage_endpoint_required" },
            { label: "blank bucket", patch: { bucket: "" }, expectedCode: "storage_bucket_required" },
            { label: "negative quota", patch: { quotaBytes: -1 }, expectedCode: "storage_invalid_quota" },
            { label: "float priority", patch: { priority: 1.5 }, expectedCode: "storage_invalid_priority" },
            { label: "zero weight", patch: { weight: 0 }, expectedCode: "storage_invalid_weight" },
            {
                label: "whitespace accessKey",
                patch: { accessKey: "   " },
                expectedCode: "storage_whitespace_credentials",
            },
            {
                label: "whitespace secretKey",
                patch: { secretKey: "\t\n" },
                expectedCode: "storage_whitespace_credentials",
            },
        ];

        for (const tc of errorCases) {
            const form: StorageEditForm = {
                ...makeStorageEditForm(original),
                ...tc.patch,
            };
            assert.throws(
                () => buildStorageUpdate(original, form, false),
                (err: unknown) => err instanceof Error && err.message === tc.expectedCode,
                tc.label,
            );
        }
    });
});

function makeValidCreateForm(overrides: Partial<StorageEditForm> = {}): StorageEditForm {
    return {
        ...makeStorageEditForm(makeBaseValues()),
        accessKey: "AKIA_TEST",
        secretKey: "SECRET_TEST",
        ...overrides,
    };
}

describe("normalizeAccessEndpointUrl", () => {
    it("normalizes null, undefined, empty, whitespace, and trimmed URLs", () => {
        const cases: Array<[string | null | undefined, string | null]> = [
            [null, null],
            [undefined, null],
            ["", null],
            ["   \t\n ", null],
            ["https://cdn.example.com/", "https://cdn.example.com/"],
            ["  https://cdn.example.com/path  ", "https://cdn.example.com/path"],
        ];

        for (const [input, expected] of cases) {
            assert.equal(normalizeAccessEndpointUrl(input), expected);
        }
    });
});

describe("storageValidationErrors", () => {
    it("returns no errors for valid create and edit forms", () => {
        assert.deepEqual(storageValidationErrors(makeValidCreateForm(), { isCreate: true }), []);
        assert.deepEqual(storageValidationErrors(makeStorageEditForm(makeBaseValues())), []);
        assert.deepEqual(
            storageValidationErrors(
                makeStorageEditForm(makeBaseValues({ quotaBytes: 0, priority: -100, weight: 1 })),
            ),
            [],
        );
        assert.deepEqual(
            storageValidationErrors(
                makeStorageEditForm(makeBaseValues({ priority: 100, weight: 100 })),
            ),
            [],
        );
    });

    it("detects missing required fields, missing create keys, and whitespace edit credentials", () => {
        const cases: Array<{
            label: string;
            form: StorageEditForm;
            isCreate?: boolean;
            expected: string[];
        }> = [
            {
                label: "missing name/endpoint/bucket and keys on create",
                form: {
                    ...makeBaseValues({ name: "  ", endpointUrl: "", bucket: "\t" }),
                    accessKey: "",
                    secretKey: "",
                },
                isCreate: true,
                expected: [
                    "storage_name_required",
                    "storage_endpoint_required",
                    "storage_bucket_required",
                    "storage_keys_required",
                ],
            },
            {
                label: "missing secretKey on create",
                form: makeValidCreateForm({ secretKey: "   " }),
                isCreate: true,
                expected: ["storage_keys_required"],
            },
            {
                label: "missing accessKey on create",
                form: makeValidCreateForm({ accessKey: "" }),
                isCreate: true,
                expected: ["storage_keys_required"],
            },
            {
                label: "whitespace accessKey on edit",
                form: { ...makeStorageEditForm(makeBaseValues()), accessKey: "   " },
                expected: ["storage_whitespace_credentials"],
            },
            {
                label: "whitespace secretKey on edit",
                form: { ...makeStorageEditForm(makeBaseValues()), secretKey: "\n\t" },
                expected: ["storage_whitespace_credentials"],
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(
                storageValidationErrors(tc.form, tc.isCreate ? { isCreate: true } : undefined),
                tc.expected,
                tc.label,
            );
        }
    });

    it("validates quotaBytes, priority, and weight bounds and integer types", () => {
        const invalidCases: Array<{
            label: string;
            patch: Partial<StorageEditForm>;
            expectedError: string;
        }> = [
            { label: "negative quota", patch: { quotaBytes: -1 }, expectedError: "storage_invalid_quota" },
            { label: "float quota", patch: { quotaBytes: 10.5 }, expectedError: "storage_invalid_quota" },
            { label: "NaN quota", patch: { quotaBytes: Number.NaN }, expectedError: "storage_invalid_quota" },
            {
                label: "Infinity quota",
                patch: { quotaBytes: Number.POSITIVE_INFINITY },
                expectedError: "storage_invalid_quota",
            },
            {
                label: "non-number quota",
                patch: { quotaBytes: "100" as unknown as number },
                expectedError: "storage_invalid_quota",
            },
            { label: "priority below -100", patch: { priority: -101 }, expectedError: "storage_invalid_priority" },
            { label: "priority above 100", patch: { priority: 101 }, expectedError: "storage_invalid_priority" },
            { label: "float priority", patch: { priority: 2.25 }, expectedError: "storage_invalid_priority" },
            { label: "NaN priority", patch: { priority: Number.NaN }, expectedError: "storage_invalid_priority" },
            {
                label: "-Infinity priority",
                patch: { priority: Number.NEGATIVE_INFINITY },
                expectedError: "storage_invalid_priority",
            },
            { label: "weight 0", patch: { weight: 0 }, expectedError: "storage_invalid_weight" },
            { label: "negative weight", patch: { weight: -5 }, expectedError: "storage_invalid_weight" },
            { label: "weight above 100", patch: { weight: 101 }, expectedError: "storage_invalid_weight" },
            { label: "float weight", patch: { weight: 1.5 }, expectedError: "storage_invalid_weight" },
            { label: "NaN weight", patch: { weight: Number.NaN }, expectedError: "storage_invalid_weight" },
            {
                label: "Infinity weight",
                patch: { weight: Number.POSITIVE_INFINITY },
                expectedError: "storage_invalid_weight",
            },
        ];

        for (const tc of invalidCases) {
            const form: StorageEditForm = {
                ...makeStorageEditForm(makeBaseValues()),
                ...tc.patch,
            };
            assert.deepEqual(storageValidationErrors(form), [tc.expectedError], tc.label);
        }
    });
});

describe("buildStorageCreate", () => {
    it("trims strings, normalizes accessEndpointUrl, and preserves credentials", () => {
        const form = makeValidCreateForm({
            name: "  Primary R2  ",
            endpointUrl: "  https://r2.example.com/  ",
            bucket: "  archive-bucket  ",
            prefix: "  org/  ",
            region: "  auto  ",
            accessEndpointUrl: "   ",
            accessKey: "  AKIA_TRIM  ",
            secretKey: "  SECRET_TRIM  ",
        });

        assert.deepEqual(buildStorageCreate(form), {
            name: "Primary R2",
            provider: "r2",
            endpointUrl: "https://r2.example.com/",
            bucket: "archive-bucket",
            prefix: "org/",
            region: "auto",
            accessEndpointUrl: null,
            accessAddressingStyle: "virtual",
            role: "pool",
            status: "active",
            quotaBytes: 1024 * 1024 * 1024,
            priority: 10,
            weight: 20,
            accessKey: "AKIA_TRIM",
            secretKey: "SECRET_TRIM",
        });

        const withAccessEndpoint = buildStorageCreate(
            makeValidCreateForm({ accessEndpointUrl: "  https://cdn.example.com/  " }),
        );
        assert.equal(withAccessEndpoint.accessEndpointUrl, "https://cdn.example.com/");
    });

    it("throws on missing required fields, missing keys, or invalid numbers", () => {
        const cases: Array<{ label: string; patch: Partial<StorageEditForm>; expectedCode: string }> = [
            { label: "missing name", patch: { name: " " }, expectedCode: "storage_name_required" },
            { label: "missing endpointUrl", patch: { endpointUrl: "" }, expectedCode: "storage_endpoint_required" },
            { label: "missing bucket", patch: { bucket: " \t " }, expectedCode: "storage_bucket_required" },
            { label: "missing accessKey", patch: { accessKey: "   " }, expectedCode: "storage_keys_required" },
            { label: "missing secretKey", patch: { secretKey: "" }, expectedCode: "storage_keys_required" },
            { label: "negative quota", patch: { quotaBytes: -10 }, expectedCode: "storage_invalid_quota" },
            { label: "float quota", patch: { quotaBytes: 1.2 }, expectedCode: "storage_invalid_quota" },
            { label: "NaN priority", patch: { priority: Number.NaN }, expectedCode: "storage_invalid_priority" },
            { label: "out-of-range priority", patch: { priority: 101 }, expectedCode: "storage_invalid_priority" },
            { label: "out-of-range weight", patch: { weight: 0 }, expectedCode: "storage_invalid_weight" },
            {
                label: "Infinity weight",
                patch: { weight: Number.POSITIVE_INFINITY },
                expectedCode: "storage_invalid_weight",
            },
        ];

        for (const tc of cases) {
            assert.throws(
                () => buildStorageCreate(makeValidCreateForm(tc.patch)),
                (err: unknown) => err instanceof Error && err.message === tc.expectedCode,
                tc.label,
            );
        }
    });
});

describe("buildStorageTest", () => {
    it("requires keys in create mode (no storageId) and trims fields", () => {
        const payload = buildStorageTest(
            makeValidCreateForm({
                endpointUrl: " https://s3.example.com ",
                bucket: " test-bucket ",
                prefix: " p/ ",
                region: " us-east-1 ",
                accessEndpointUrl: " https://cdn.example.com ",
                accessKey: " AK ",
                secretKey: " SK ",
            }),
        );

        assert.deepEqual(payload, {
            storageId: null,
            endpointUrl: "https://s3.example.com",
            bucket: "test-bucket",
            prefix: "p/",
            region: "us-east-1",
            accessEndpointUrl: "https://cdn.example.com",
            accessKey: "AK",
            secretKey: "SK",
        });

        assert.throws(
            () => buildStorageTest(makeStorageEditForm(makeBaseValues())),
            (err: unknown) => err instanceof Error && err.message === "storage_keys_required",
        );
        assert.throws(
            () => buildStorageTest(makeStorageEditForm(makeBaseValues()), "   "),
            (err: unknown) => err instanceof Error && err.message === "storage_keys_required",
        );
    });

    it("allows blank keys in edit mode when storageId is provided, while rejecting whitespace-only keys", () => {
        const payload = buildStorageTest(
            makeStorageEditForm(makeBaseValues({ accessEndpointUrl: "  " })),
            "  storage-1  ",
        );
        assert.deepEqual(payload, {
            storageId: "storage-1",
            endpointUrl: "https://account.r2.cloudflarestorage.com/",
            bucket: "archive-bucket",
            prefix: "org/",
            region: "auto",
            accessEndpointUrl: null,
            accessKey: "",
            secretKey: "",
        });

        for (const [label, patch, storageId] of [
            ["edit whitespace accessKey", { accessKey: "  " }, "storage-1"],
            ["edit whitespace secretKey", { secretKey: "\t" }, "storage-1"],
            ["create whitespace accessKey", { accessKey: "  ", secretKey: "SK" }, undefined],
            ["create whitespace secretKey", { accessKey: "AK", secretKey: "  " }, undefined],
        ] as Array<[string, Partial<StorageEditForm>, string | undefined]>) {
            assert.throws(
                () => buildStorageTest({ ...makeStorageEditForm(makeBaseValues()), ...patch }, storageId),
                (err: unknown) => err instanceof Error && err.message === "storage_whitespace_credentials",
                label,
            );
        }

        assert.throws(
            () => buildStorageTest(makeValidCreateForm({ endpointUrl: "  " }), "storage-1"),
            (err: unknown) => err instanceof Error && err.message === "storage_endpoint_required",
        );
        assert.throws(
            () => buildStorageTest(makeValidCreateForm({ bucket: "" }), "storage-1"),
            (err: unknown) => err instanceof Error && err.message === "storage_bucket_required",
        );
    });
});

describe("buildStorageOpCreate", () => {
    it("builds valid migrate operations with normalized optional fields", () => {
        assert.deepEqual(
            buildStorageOpCreate({
                type: "migrate",
                source: "  src-1  ",
                target: "  dst-1  ",
                orgId: "  org-1  ",
                deleteSourceAfterDays: 0,
            }),
            {
                type: "migrate",
                source: "src-1",
                target: "dst-1",
                orgId: "org-1",
                kind: null,
                deleteSourceAfterDays: 0,
            },
        );

        assert.deepEqual(
            buildStorageOpCreate({
                type: "migrate",
                source: "src-1",
                target: "dst-1",
                orgId: "   ",
                deleteSourceAfterDays: 365,
            }),
            {
                type: "migrate",
                source: "src-1",
                target: "dst-1",
                orgId: null,
                kind: null,
                deleteSourceAfterDays: 365,
            },
        );

        assert.deepEqual(
            buildStorageOpCreate({
                type: "migrate",
                source: "src-1",
                target: "dst-1",
            }),
            {
                type: "migrate",
                source: "src-1",
                target: "dst-1",
                orgId: null,
                kind: null,
                deleteSourceAfterDays: null,
            },
        );
    });

    it("builds valid verify operations for quick and deep kinds", () => {
        assert.deepEqual(
            buildStorageOpCreate({
                type: "verify",
                source: "  src-1  ",
                target: "   ",
                orgId: " org-2 ",
                kind: "quick",
            }),
            {
                type: "verify",
                source: "src-1",
                target: null,
                orgId: "org-2",
                kind: "quick",
                deleteSourceAfterDays: null,
            },
        );

        assert.deepEqual(
            buildStorageOpCreate({
                type: "verify",
                source: "src-1",
                kind: "deep",
            }),
            {
                type: "verify",
                source: "src-1",
                target: null,
                orgId: null,
                kind: "deep",
                deleteSourceAfterDays: null,
            },
        );
    });

    it("rejects invalid source, target, deleteSourceAfterDays, kind, and op type", () => {
        const cases: Array<{
            label: string;
            input: StorageOpCreateInput;
            expectedCode: string;
        }> = [
            {
                label: "blank source",
                input: { type: "verify", source: "   ", kind: "quick" },
                expectedCode: "storage_source_required",
            },
            {
                label: "migrate missing target",
                input: { type: "migrate", source: "src-1", target: "  " },
                expectedCode: "storage_op_target_required",
            },
            {
                label: "migrate same source and target",
                input: { type: "migrate", source: "src-1", target: " src-1 " },
                expectedCode: "storage_op_same_storage",
            },
            {
                label: "migrate negative deleteSourceAfterDays",
                input: { type: "migrate", source: "src-1", target: "dst-1", deleteSourceAfterDays: -1 },
                expectedCode: "storage_op_invalid_delete_days",
            },
            {
                label: "migrate deleteSourceAfterDays > 365",
                input: { type: "migrate", source: "src-1", target: "dst-1", deleteSourceAfterDays: 366 },
                expectedCode: "storage_op_invalid_delete_days",
            },
            {
                label: "migrate float deleteSourceAfterDays",
                input: { type: "migrate", source: "src-1", target: "dst-1", deleteSourceAfterDays: 7.5 },
                expectedCode: "storage_op_invalid_delete_days",
            },
            {
                label: "verify with target",
                input: { type: "verify", source: "src-1", target: "dst-1", kind: "quick" },
                expectedCode: "storage_op_target_not_allowed",
            },
            {
                label: "verify missing kind",
                input: { type: "verify", source: "src-1", kind: null },
                expectedCode: "storage_op_kind_required",
            },
            {
                label: "verify invalid kind",
                input: {
                    type: "verify",
                    source: "src-1",
                    kind: "full" as unknown as StorageOpCreateInput["kind"],
                },
                expectedCode: "storage_op_kind_required",
            },
            {
                label: "invalid type",
                input: {
                    type: "compact" as unknown as StorageOpCreateInput["type"],
                    source: "src-1",
                },
                expectedCode: "storage_op_invalid_type",
            },
        ];

        for (const tc of cases) {
            assert.throws(
                () => buildStorageOpCreate(tc.input),
                (err: unknown) => err instanceof Error && err.message === tc.expectedCode,
                tc.label,
            );
        }
    });
});

describe("buildOrgStoragePolicy", () => {
    it("clears storageId in pool mode and trims required storageId in pinned mode", () => {
        assert.deepEqual(buildOrgStoragePolicy("pool"), { mode: "pool", storageId: null });
        assert.deepEqual(buildOrgStoragePolicy("pool", "r2-primary"), {
            mode: "pool",
            storageId: null,
        });
        assert.deepEqual(buildOrgStoragePolicy("pinned", "  r2-primary  "), {
            mode: "pinned",
            storageId: "r2-primary",
        });
    });

    it("throws on missing storageId in pinned mode and on invalid mode", () => {
        for (const badId of [undefined, null, "", "   "]) {
            assert.throws(
                () => buildOrgStoragePolicy("pinned", badId),
                (err: unknown) => err instanceof Error && err.message === "storage_id_required",
            );
        }

        assert.throws(
            () => buildOrgStoragePolicy("replica" as unknown as OrgStoragePolicyMode, "r2-primary"),
            (err: unknown) => err instanceof Error && err.message === "storage_policy_invalid_mode",
        );
    });
});

describe("formatStorageBytes / formatBytes", () => {
    it("aliases formatBytes to formatStorageBytes", () => {
        assert.equal(formatBytes, formatStorageBytes);
    });

    it("formats 0, invalid/negative values, and IEC units B through PiB", () => {
        const cases: Array<[number, string]> = [
            [0, "0 B"],
            [-1, "0 B"],
            [-1024, "0 B"],
            [Number.NaN, "0 B"],
            [Number.POSITIVE_INFINITY, "0 B"],
            [Number.NEGATIVE_INFINITY, "0 B"],
            [1, "1 B"],
            [512, "512 B"],
            [1023, "1023 B"],
            [1024, "1 KiB"],
            [1536, "1.5 KiB"],
            [1024 ** 2, "1 MiB"],
            [1024 ** 3, "1 GiB"],
            [2.25 * 1024 ** 3, "2.25 GiB"],
            [1024 ** 4, "1 TiB"],
            [1024 ** 5, "1 PiB"],
            [2 * 1024 ** 6, "2048 PiB"],
        ];

        for (const [bytes, expected] of cases) {
            assert.equal(formatStorageBytes(bytes), expected);
            assert.equal(formatBytes(bytes), expected);
        }
    });
});

describe("computeUsagePercent", () => {
    it("handles zero, negative, and non-finite inputs", () => {
        const zeroCases: Array<[number, number]> = [
            [100, 0],
            [100, -10],
            [100, Number.NaN],
            [100, Number.POSITIVE_INFINITY],
            [0, 1000],
            [-50, 1000],
            [Number.NaN, 1000],
            [Number.POSITIVE_INFINITY, 1000],
        ];

        for (const [used, quota] of zeroCases) {
            assert.equal(computeUsagePercent(used, quota), 0);
        }
    });

    it("rounds to 0.1% and caps at 100%", () => {
        const cases: Array<[number, number, number]> = [
            [1, 3, 33.3],
            [2, 3, 66.7],
            [1, 8, 12.5],
            [100, 100, 100],
            [150, 100, 100],
        ];

        for (const [used, quota, expected] of cases) {
            assert.equal(computeUsagePercent(used, quota), expected);
        }
    });
});

describe("summarizeCapacity", () => {
    const GB = 1e9;
    const bucket = (
        quota: number,
        used: number,
        extra: Partial<Parameters<typeof summarizeCapacity>[0][number]> = {},
    ) => ({
        status: "active" as const,
        quotaBytes: quota * GB,
        usedBytes: used * GB,
        replicaBytes: 0,
        ...extra,
    });

    it("adds up all quotas but only counts free space of enabled buckets", () => {
        const total = summarizeCapacity([
            bucket(5, 4, { status: "readonly" }),
            bucket(100, 0),
            bucket(10, 2, { replicaBytes: 2 * GB }),
            bucket(85, 12, { status: "disabled" }),
        ]);
        assert.equal(total.quotaBytes, 200 * GB);
        assert.equal(total.usedBytes, 20 * GB);
        assert.equal(total.percent, 10);
        assert.equal(total.freeBytes, 106 * GB);
        assert.equal(total.unlimitedCount, 0);
    });

    it("keeps buckets without a quota out of the total", () => {
        const total = summarizeCapacity([bucket(0, 3), bucket(10, 12)]);
        assert.equal(total.quotaBytes, 10 * GB);
        assert.equal(total.usedBytes, 12 * GB);
        assert.equal(total.percent, 100);
        assert.equal(total.freeBytes, 0);
        assert.equal(total.unlimitedCount, 1);
        assert.equal(total.unlimitedUsedBytes, 3 * GB);
        assert.equal(summarizeCapacity([]).percent, 0);
    });
});
