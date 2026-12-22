import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    buildTasksQueryParams,
    canCancelTask,
    canRequeueTask,
    formatDurationLabel,
    formatTaskDurationMs,
    formatTaskWaitReason,
    parseGlobalMaxConcurrent,
    parsePriorityInput,
    TASK_PRIORITY_MAX,
    TASK_PRIORITY_MIN,
    type TaskState,
    type TaskWaitReason,
} from "../src/features/sd/scheduler-types.ts";

const ALL_TASK_STATES: readonly TaskState[] = [
    "queued",
    "assigned",
    "running",
    "pausing",
    "paused",
    "stopping",
    "finishing",
    "done",
    "failed",
    "canceled",
];

describe("parsePriorityInput", () => {
    it("accepts valid integers, boundary values, and trimmed integer strings", () => {
        const cases: Array<[string | number, number]> = [
            [0, 0],
            [-0, 0],
            [42, 42],
            [-15, -15],
            [TASK_PRIORITY_MIN, TASK_PRIORITY_MIN],
            [TASK_PRIORITY_MAX, TASK_PRIORITY_MAX],
            ["0", 0],
            ["-0", 0],
            ["  120  ", 120],
            ["\t-250\n", -250],
            ["+75", 75],
            [String(TASK_PRIORITY_MIN), TASK_PRIORITY_MIN],
            [String(TASK_PRIORITY_MAX), TASK_PRIORITY_MAX],
        ];

        for (const [input, expected] of cases) {
            const actual = parsePriorityInput(input);
            assert.equal(actual, expected);
            assert.equal(Object.is(actual, -0), false);
        }
    });

    it("rejects floats, NaN, infinities, empty strings, non-numeric strings, and out-of-range values", () => {
        const invalidCases: Array<string | number> = [
            "",
            "   ",
            "abc",
            "0x10",
            "-0x1",
            "0b10",
            "0o10",
            "1e2",
            "1E2",
            "1_0",
            "999999999999999999999",
            "-999999999999999999999",
            Number.MAX_SAFE_INTEGER + 1,
            Number.MIN_SAFE_INTEGER - 1,
            1e21,
            "1.5",
            "-0.1",
            1.5,
            -99.9,
            Number.NaN,
            Number.POSITIVE_INFINITY,
            Number.NEGATIVE_INFINITY,
            "Infinity",
            TASK_PRIORITY_MIN - 1,
            TASK_PRIORITY_MAX + 1,
            String(TASK_PRIORITY_MIN - 1),
            String(TASK_PRIORITY_MAX + 1),
            null as unknown as string,
            undefined as unknown as string,
        ];

        for (const input of invalidCases) {
            assert.throws(
                () => parsePriorityInput(input),
                (err: unknown) =>
                    err instanceof Error && err.message === "task_invalid_priority",
            );
        }
    });
});

describe("parseGlobalMaxConcurrent", () => {
    it("accepts zero, positive integers, and trimmed strings", () => {
        const cases: Array<[string | number, number]> = [
            [0, 0],
            [-0, 0],
            [1, 1],
            [25, 25],
            ["0", 0],
            ["-0", 0],
            ["  8 ", 8],
            ["+12", 12],
        ];

        for (const [input, expected] of cases) {
            const actual = parseGlobalMaxConcurrent(input);
            assert.equal(actual, expected);
            assert.equal(Object.is(actual, -0), false);
        }
    });

    it("rejects negative integers, floats, NaN, infinities, and invalid strings", () => {
        const invalidCases: Array<string | number> = [
            -1,
            -100,
            "-1",
            "-5",
            1.25,
            "2.5",
            "",
            "   ",
            "ten",
            "0x10",
            "0b10",
            "0o10",
            "1e2",
            "1E2",
            "1_0",
            "999999999999999999999",
            Number.MAX_SAFE_INTEGER + 1,
            1e21,
            Number.NaN,
            Number.POSITIVE_INFINITY,
            Number.NEGATIVE_INFINITY,
            null as unknown as number,
            undefined as unknown as number,
        ];

        for (const input of invalidCases) {
            assert.throws(
                () => parseGlobalMaxConcurrent(input),
                (err: unknown) =>
                    err instanceof Error &&
                    err.message === "scheduler_invalid_max_concurrent",
            );
        }
    });
});

describe("canRequeueTask", () => {
    it("returns true only for failed state and false for every other task state", () => {
        for (const state of ALL_TASK_STATES) {
            assert.equal(canRequeueTask({ state }), state === "failed");
        }
    });
});

describe("canCancelTask", () => {
    it("returns true for active states and false for terminal states", () => {
        const activeStates = new Set<TaskState>([
            "queued",
            "assigned",
            "running",
            "pausing",
            "paused",
            "stopping",
            "finishing",
        ]);
        const terminalStates = new Set<TaskState>(["done", "failed", "canceled"]);

        for (const state of ALL_TASK_STATES) {
            if (activeStates.has(state)) {
                assert.equal(canCancelTask({ state }), true);
            } else {
                assert.equal(terminalStates.has(state), true);
                assert.equal(canCancelTask({ state }), false);
            }
        }
    });
});

describe("formatTaskWaitReason", () => {
    it("returns empty string for null, empty, or whitespace-only inputs", () => {
        assert.equal(formatTaskWaitReason(null), "");
        assert.equal(formatTaskWaitReason(""), "");
        assert.equal(formatTaskWaitReason("   \t "), "");
    });

    it("formats all known TaskWaitReason values (including trimmed variants)", () => {
        const known: Record<TaskWaitReason, string> = {
            global_limit: "Global concurrency limit",
            org_limit: "Organization concurrency limit",
            no_storage_capacity: "No storage capacity",
            no_executor: "No available executor",
            requirements_unmet: "Requirements unmet",
            dispatch_paused: "Dispatch paused",
        };

        for (const [reason, expected] of Object.entries(known)) {
            assert.equal(formatTaskWaitReason(reason), expected);
            assert.equal(formatTaskWaitReason(`  ${reason}  `), expected);
        }
    });

    it("returns trimmed raw string for unknown non-empty wait reasons", () => {
        assert.equal(formatTaskWaitReason("custom_reason"), "custom_reason");
        assert.equal(formatTaskWaitReason("  pinned_node_busy  "), "pinned_node_busy");
    });
});

describe("formatTaskDurationMs", () => {
    it("computes duration from queuedAt to finishedAt when finishedAt is provided", () => {
        assert.equal(
            formatTaskDurationMs(
                "2026-12-20T10:00:00.000Z",
                "2026-12-20T10:02:30.500Z",
            ),
            150_500,
        );
    });

    it("uses nowMs when finishedAt is null and clamps negative durations to 0", () => {
        const startIso = "2026-12-20T10:00:00.000Z";
        const startMs = Date.parse(startIso);

        assert.equal(formatTaskDurationMs(startIso, null, startMs + 45_000), 45_000);
        assert.equal(formatTaskDurationMs(startIso, null, startMs - 5_000), 0);
        assert.equal(
            formatTaskDurationMs(
                "2026-12-20T10:05:00.000Z",
                "2026-12-20T10:00:00.000Z",
            ),
            0,
        );
    });

    it("falls back to Date.now() when finishedAt is null and nowMs is omitted", () => {
        const recentIso = new Date(Date.now() - 10_000).toISOString();
        const duration = formatTaskDurationMs(recentIso, null);
        assert.equal(duration >= 9_000 && duration <= 60_000, true);
    });

    it("returns 0 when queuedAt, finishedAt, or nowMs is invalid", () => {
        assert.equal(formatTaskDurationMs("not-a-date", "2026-12-20T10:00:00.000Z"), 0);
        assert.equal(formatTaskDurationMs("2026-12-20T10:00:00.000Z", "bad-date"), 0);
        assert.equal(formatTaskDurationMs("2026-12-20T10:00:00.000Z", null, Number.NaN), 0);
        assert.equal(
            formatTaskDurationMs(
                "2026-12-20T10:00:00.000Z",
                null,
                Number.POSITIVE_INFINITY,
            ),
            0,
        );
    });
});

describe("formatDurationLabel", () => {
    it("formats zero, negative, non-finite, and sub-minute durations", () => {
        const cases: Array<[number, string]> = [
            [Number.NaN, "0s"],
            [Number.POSITIVE_INFINITY, "0s"],
            [Number.NEGATIVE_INFINITY, "0s"],
            [-5000, "0s"],
            [0, "0s"],
            [999, "0s"],
            [1000, "1s"],
            [59_999, "59s"],
        ];

        for (const [ms, expected] of cases) {
            assert.equal(formatDurationLabel(ms), expected);
        }
    });

    it("formats minute, hour, and day durations with compact secondary units", () => {
        const cases: Array<[number, string]> = [
            [60_000, "1m"],
            [65_000, "1m 5s"],
            [3_599_000, "59m 59s"],
            [3_600_000, "1h"],
            [3_660_000, "1h 1m"],
            [3_659_000, "1h"],
            [86_399_000, "23h 59m"],
            [86_400_000, "1d"],
            [90_000_000, "1d 1h"],
            [255_600_000, "2d 23h"],
        ];

        for (const [ms, expected] of cases) {
            assert.equal(formatDurationLabel(ms), expected);
        }
    });
});

describe("buildTasksQueryParams", () => {
    it("defaults invalid or omitted pagination to page=1 and pageSize=50 and omits blank filters", () => {
        const invalidPaginationCases = [
            {},
            { page: 0, pageSize: 0 },
            { page: -2, pageSize: -10 },
            { page: 1.5, pageSize: 25.5 },
            { page: Number.NaN, pageSize: Number.POSITIVE_INFINITY },
            { state: "   ", executor: "", node: "\t", oid: undefined },
        ];

        for (const filters of invalidPaginationCases) {
            const params = buildTasksQueryParams(filters);
            assert.equal(params.get("page"), "1");
            assert.equal(params.get("pageSize"), "50");
            assert.equal(params.has("state"), false);
            assert.equal(params.has("executor"), false);
            assert.equal(params.has("node"), false);
            assert.equal(params.has("oid"), false);
            assert.equal(params.toString(), "page=1&pageSize=50");
        }
    });

    it("includes valid pagination and trimmed non-empty filter fields", () => {
        const params = buildTasksQueryParams({
            page: 3,
            pageSize: 25,
            state: " running ",
            executor: " k8s ",
            node: " node-1 ",
            oid: " org-42 ",
        });

        assert.equal(params.get("page"), "3");
        assert.equal(params.get("pageSize"), "25");
        assert.equal(params.get("state"), "running");
        assert.equal(params.get("executor"), "k8s");
        assert.equal(params.get("node"), "node-1");
        assert.equal(params.get("oid"), "org-42");
        assert.equal(
            params.toString(),
            "page=3&pageSize=25&state=running&executor=k8s&node=node-1&oid=org-42",
        );
    });
});
