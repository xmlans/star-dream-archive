import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    buildNodeComposeSnippet,
    buildNodeEnvSnippet,
    canDeleteNode,
    DEFAULT_OFFLINE_AFTER_SECONDS,
    formatCpuLoad,
    formatDiskUsage,
    formatMemoryUsage,
    formatNodeLabels,
    getNodeActiveTaskCount,
    getNodeActiveTaskIds,
    isNodeOnline,
    NODE_NAME_MAX_LENGTH,
    parseLabelsInput,
    validateNodeCreate,
    validateNodeUpdate,
} from "../src/features/sd/nodes-helpers.ts";

it("uses the API runningTasks list to count slots and guard deletion", () => {
    const node = {
        revokedAt: "2026-12-20T12:00:00Z",
        runningTasks: [{ taskId: "t1", crawlId: "c1", state: "paused" }],
    };
    assert.deepEqual(getNodeActiveTaskIds(node), ["t1"]);
    assert.equal(getNodeActiveTaskCount(node), 1);
    assert.equal(canDeleteNode(node), false);
    assert.deepEqual(validateNodeCreate({ name: "node", slotsTotal: 16 }), []);
    assert.deepEqual(validateNodeUpdate({ name: "node", slotsTotal: 17 }), ["node_invalid_slots"]);
});

describe("isNodeOnline", () => {
    it("returns false for missing, invalid lastSeen, or invalid offlineAfterSeconds", () => {
        const now = Date.parse("2026-12-20T12:00:00.000Z");
        assert.equal(isNodeOnline({ lastSeen: null }, DEFAULT_OFFLINE_AFTER_SECONDS, now), false);
        assert.equal(isNodeOnline({ lastSeen: "" }, DEFAULT_OFFLINE_AFTER_SECONDS, now), false);
        assert.equal(isNodeOnline({ lastSeen: "not-a-date" }, DEFAULT_OFFLINE_AFTER_SECONDS, now), false);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T11:59:50.000Z" }, 0, now), false);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T11:59:50.000Z" }, -10, now), false);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T11:59:50.000Z" }, Number.NaN, now), false);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T11:59:50.000Z" }, 45, Number.NaN), false);
    });

    it("compares elapsed time against offlineAfterSeconds boundary", () => {
        const now = Date.parse("2026-12-20T12:00:45.000Z");
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T12:00:00.000Z" }, 45, now), true);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T11:59:59.999Z" }, 45, now), false);
        assert.equal(isNodeOnline({ lastSeen: "2026-12-20T12:00:30.000Z" }, undefined, now), true);
    });

    it("uses Date.now() when nowMs is omitted", () => {
        const recent = new Date(Date.now() - 5_000).toISOString();
        const stale = new Date(Date.now() - 120_000).toISOString();
        assert.equal(isNodeOnline({ lastSeen: recent }), true);
        assert.equal(isNodeOnline({ lastSeen: stale }), false);
    });
});

describe("formatNodeLabels & parseLabelsInput", () => {
    it("formats label maps and skips blank or non-string entries", () => {
        assert.equal(formatNodeLabels(null), "");
        assert.equal(formatNodeLabels(undefined), "");
        assert.equal(formatNodeLabels({}), "");
        assert.equal(
            formatNodeLabels({
                " region ": " us-east ",
                tier: "high-mem",
                empty: "   ",
                "   ": "ignored",
                bad: 123 as unknown as string,
            }),
            "region=us-east, tier=high-mem",
        );
    });

    it("parses empty and valid comma-separated key=value pairs", () => {
        assert.deepEqual(parseLabelsInput(""), {});
        assert.deepEqual(parseLabelsInput("   \t\n "), {});
        assert.deepEqual(parseLabelsInput("region=us-east, tier = nvme , env=prod=1"), {
            region: "us-east",
            tier: "nvme",
            env: "prod=1",
        });
    });

    it("throws node_invalid_labels on malformed inputs", () => {
        const invalid: unknown[] = [
            null,
            123,
            "region",
            "=value",
            "key=",
            "key=   ",
            "key with space=val",
            "region=us-east,",
            "region=us-east, , tier=ssd",
        ];
        for (const input of invalid) {
            assert.throws(
                () => parseLabelsInput(input as string),
                (err: unknown) => err instanceof Error && err.message === "node_invalid_labels",
            );
        }
    });
});

describe("validateNodeCreate & validateNodeUpdate", () => {
    it("accepts valid inputs for create and update", () => {
        const valid = { name: "eu-crawler-01", slotsTotal: 4, labelsRaw: "region=eu, tier=ssd" };
        assert.deepEqual(validateNodeCreate(valid), []);
        assert.deepEqual(validateNodeUpdate(valid), []);
        assert.deepEqual(validateNodeCreate({ name: "a".repeat(NODE_NAME_MAX_LENGTH), slotsTotal: 1 }), []);
    });

    it("returns expected error codes for invalid name, slotsTotal, and labelsRaw", () => {
        const cases: Array<{
            input: { name: string; slotsTotal: number; labelsRaw?: string };
            expected: string[];
        }> = [
            { input: { name: "   ", slotsTotal: 2 }, expected: ["node_name_required"] },
            {
                input: { name: "x".repeat(NODE_NAME_MAX_LENGTH + 1), slotsTotal: 2 },
                expected: ["node_name_too_long"],
            },
            { input: { name: "node-1", slotsTotal: 0 }, expected: ["node_invalid_slots"] },
            { input: { name: "node-1", slotsTotal: -2 }, expected: ["node_invalid_slots"] },
            { input: { name: "node-1", slotsTotal: 1.5 }, expected: ["node_invalid_slots"] },
            { input: { name: "node-1", slotsTotal: Number.NaN }, expected: ["node_invalid_slots"] },
            {
                input: { name: "", slotsTotal: 0, labelsRaw: "badlabel" },
                expected: ["node_name_required", "node_invalid_slots", "node_invalid_labels"],
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(validateNodeCreate(tc.input), tc.expected);
            assert.deepEqual(validateNodeUpdate(tc.input), tc.expected);
        }
    });
});

describe("formatMemoryUsage", () => {
    it("handles missing or invalid memTotal, missing memAvailable, and clamping", () => {
        const gi = 1024 ** 3;
        assert.equal(formatMemoryUsage(null, gi), "—");
        assert.equal(formatMemoryUsage(0, 0), "—");
        assert.equal(formatMemoryUsage(-1024, 512), "—");
        assert.equal(formatMemoryUsage(Number.NaN, 512), "—");
        assert.equal(formatMemoryUsage(8 * gi, null), "8 GiB total");
        assert.equal(formatMemoryUsage(8 * gi, Number.NaN), "8 GiB total");
        assert.equal(formatMemoryUsage(8 * gi, 2 * gi), "6 GiB / 8 GiB (75%)");
        assert.equal(formatMemoryUsage(8 * gi, 10 * gi), "0 B / 8 GiB (0%)");
        assert.equal(formatMemoryUsage(8 * gi, -gi), "8 GiB / 8 GiB (100%)");
    });
});

describe("formatDiskUsage", () => {
    it("formats free and total combinations cleanly", () => {
        const gi = 1024 ** 3;
        assert.equal(formatDiskUsage(null, null), "—");
        assert.equal(formatDiskUsage(0, -1), "—");
        assert.equal(formatDiskUsage(100 * gi, 40 * gi), "40 GiB free / 100 GiB");
        assert.equal(formatDiskUsage(null, 25 * gi), "25 GiB free");
        assert.equal(formatDiskUsage(100 * gi, null), "100 GiB total");
        assert.equal(formatDiskUsage(100 * gi, 0), "0 B free / 100 GiB");
    });
});

describe("formatCpuLoad", () => {
    it("formats load1 and cpuCount combinations cleanly", () => {
        assert.equal(formatCpuLoad(null, null), "—");
        assert.equal(formatCpuLoad(-0.5, 0), "—");
        assert.equal(formatCpuLoad(null, 8), "— (8 CPU)");
        assert.equal(formatCpuLoad(2.5, null), "2.50");
        assert.equal(formatCpuLoad(0, 4), "0.00 / 4 CPU (0%)");
        assert.equal(formatCpuLoad(2, 4), "2.00 / 4 CPU (50%)");
    });
});

describe("canDeleteNode", () => {
    it("requires revokedAt and zero active tasks", () => {
        assert.equal(canDeleteNode({ revokedAt: null, activeTasks: 0, activeTaskIds: [] }), false);
        assert.equal(canDeleteNode({ revokedAt: "", activeTasks: 0 }), false);
        assert.equal(
            canDeleteNode({ revokedAt: "2026-12-20T00:00:00Z", activeTasks: 1, activeTaskIds: [] }),
            false,
        );
        assert.equal(
            canDeleteNode({
                revokedAt: "2026-12-20T00:00:00Z",
                activeTasks: 0,
                activeTaskIds: ["task-1"],
            }),
            false,
        );
        assert.equal(
            canDeleteNode({
                revokedAt: "2026-12-20T00:00:00Z",
                activeTasks: 0,
                activeTaskIds: [],
            }),
            true,
        );
    });
});

describe("buildNodeEnvSnippet & buildNodeComposeSnippet", () => {
    it("builds .env snippet with defaults and optional region", () => {
        assert.equal(
            buildNodeEnvSnippet({ registrationCode: "sdr_abc123" }),
            [
                "SD_MAIN_URL=https://archive.example.com",
                "SD_REGISTRATION_CODE=sdr_abc123",
                "SD_SLOTS=1",
            ].join("\n"),
        );

        assert.equal(
            buildNodeEnvSnippet({
                registrationCode: "sdr_xyz",
                mainUrl: "  https://sd.example.org  ",
                slotsTotal: 3.9,
                region: "  ap-east  ",
            }),
            [
                "SD_MAIN_URL=https://sd.example.org",
                "SD_REGISTRATION_CODE=sdr_xyz",
                "SD_SLOTS=3",
                "SD_REGION=ap-east",
            ].join("\n"),
        );

        assert.equal(
            buildNodeEnvSnippet({
                registrationCode: "sdr_fallback",
                slotsTotal: 0,
                region: "   ",
            }),
            [
                "SD_MAIN_URL=https://archive.example.com",
                "SD_REGISTRATION_CODE=sdr_fallback",
                "SD_SLOTS=1",
            ].join("\n"),
        );
    });

    it("wraps env snippet inside compose instructions", () => {
        const compose = buildNodeComposeSnippet({
            registrationCode: "sdr_compose",
            mainUrl: "https://archive.test",
            slotsTotal: 2,
            region: "us-west",
        });

        assert.equal(
            compose,
            [
                "# .env (in agent/)",
                "SD_MAIN_URL=https://archive.test",
                "SD_REGISTRATION_CODE=sdr_compose",
                "SD_SLOTS=2",
                "SD_REGION=us-west",
                "",
                "# Start the node agent",
                "docker compose up -d",
            ].join("\n"),
        );
    });
});
