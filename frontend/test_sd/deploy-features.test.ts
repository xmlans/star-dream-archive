import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    isDockerDeploy,
    isFeatureEnabled,
    unsupportedFeatureNotice,
    type SdFeatureFlags,
    type SdFeatureKey,
} from "../src/features/sd/deploy-features.ts";

const ALL_FEATURE_KEYS: readonly SdFeatureKey[] = [
    "k8sExecutor",
    "profileBrowser",
    "qa",
    "dedupe",
    "crawlerProxies",
    "liveWatch",
];

function makeFlags(
    deployMode: "k8s" | "docker",
    value: boolean,
): SdFeatureFlags {
    return {
        deployMode,
        k8sExecutor: value,
        profileBrowser: value,
        qa: value,
        dedupe: value,
        crawlerProxies: value,
        liveWatch: value,
    };
}

describe("isDockerDeploy", () => {
    it("returns true only when deployMode is 'docker'", () => {
        assert.equal(isDockerDeploy(makeFlags("docker", false)), true);
        assert.equal(isDockerDeploy(makeFlags("k8s", true)), false);
        assert.equal(isDockerDeploy(null), false);
        assert.equal(isDockerDeploy(undefined), false);
    });
});

describe("isFeatureEnabled", () => {
    it("returns true for all keys when flags are all true", () => {
        const flags = makeFlags("k8s", true);
        for (const key of ALL_FEATURE_KEYS) {
            assert.equal(isFeatureEnabled(flags, key), true);
        }
    });

    it("returns false for all keys when flags are all false", () => {
        const flags = makeFlags("docker", false);
        for (const key of ALL_FEATURE_KEYS) {
            assert.equal(isFeatureEnabled(flags, key), false);
        }
    });

    it("defaults to true when features object is null, undefined, or missing a key", () => {
        for (const key of ALL_FEATURE_KEYS) {
            assert.equal(isFeatureEnabled(null, key), true);
            assert.equal(isFeatureEnabled(undefined, key), true);
            const partial = {
                deployMode: "docker",
            } as unknown as SdFeatureFlags;
            assert.equal(isFeatureEnabled(partial, key), true);
        }
    });

    it("respects per-flag boolean overrides", () => {
        for (const enabledKey of ALL_FEATURE_KEYS) {
            const flags = makeFlags("docker", false);
            flags[enabledKey] = true;
            for (const key of ALL_FEATURE_KEYS) {
                assert.equal(isFeatureEnabled(flags, key), key === enabledKey);
            }
        }
    });
});

describe("unsupportedFeatureNotice", () => {
    it("returns a distinct Kubernetes notice for every SdFeatureKey", () => {
        const notices = new Set<string>();
        for (const key of ALL_FEATURE_KEYS) {
            const msg = unsupportedFeatureNotice(key);
            assert.equal(typeof msg, "string");
            assert.equal(msg.length > 0, true);
            assert.match(msg, /Kubernetes deployment mode/);
            notices.add(msg);
        }
        assert.equal(notices.size, ALL_FEATURE_KEYS.length);
    });

    it("falls back to generic notice for an unknown feature key", () => {
        const msg = unsupportedFeatureNotice(
            "unknownFeature" as unknown as SdFeatureKey,
        );
        assert.equal(msg, "Requires Kubernetes deployment mode.");
    });
});
