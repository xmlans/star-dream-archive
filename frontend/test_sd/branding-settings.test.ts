import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    BRANDING_ASSET_LIMITS,
    buildBrandingUpdate,
    formatBrandTitle,
    isValidHttpUrl,
    parseFeaturedCollections,
    resolveBrandingAssetUrl,
    validateBrandingAssetFile,
    validateBrandingForm,
    type BrandingAssetKind,
    type BrandingFormInput,
    type BrandingSettingsOut,
} from "../src/features/sd/branding-helpers.ts";
import {
    buildSystemSettingsUpdate,
    DEFAULT_SYSTEM_SETTINGS,
    EXECUTOR_PREFERENCES,
    formatAllowlistText,
    parseAllowlistText,
    validateSystemSettingsForm,
    type ExecutorPreference,
    type SystemSettingsOut,
} from "../src/features/sd/settings-helpers.ts";

function makeValidBrandingForm(
    overrides: Partial<BrandingFormInput> = {},
): BrandingFormInput {
    return {
        siteName: "Archive Portal",
        titleTemplate: "{page} – {siteName}",
        description: "Preserving public web records.",
        homepage: "portal",
        portalIntro: "Welcome to the archive.",
        footerText: "Archive Team",
        sourceCodeUrl: "https://github.com/example/archive",
        portalFeaturedCollections: ["news", "science"],
        ...overrides,
    };
}

function cloneSystemSettings(
    overrides: {
        storage?: Partial<SystemSettingsOut["storage"]>;
        security?: Partial<SystemSettingsOut["security"]>;
        scheduler?: Partial<SystemSettingsOut["scheduler"]>;
        crawlerResources?: Partial<SystemSettingsOut["crawlerResources"]>;
    } = {},
): SystemSettingsOut {
    return {
        storage: { ...DEFAULT_SYSTEM_SETTINGS.storage, ...overrides.storage },
        security: {
            ...DEFAULT_SYSTEM_SETTINGS.security,
            privateEndpointAllowlist: [
                ...DEFAULT_SYSTEM_SETTINGS.security.privateEndpointAllowlist,
            ],
            storageEndpointAllowlist: [
                ...DEFAULT_SYSTEM_SETTINGS.security.storageEndpointAllowlist,
            ],
            ...overrides.security,
        },
        scheduler: { ...DEFAULT_SYSTEM_SETTINGS.scheduler, ...overrides.scheduler },
        crawlerResources: {
            ...DEFAULT_SYSTEM_SETTINGS.crawlerResources,
            ...overrides.crawlerResources,
        },
    };
}

describe("isValidHttpUrl", () => {
    it("accepts valid http and https URLs including trimmed inputs", () => {
        const validUrls = [
            "http://example.com",
            "https://example.com",
            "  https://archive.example.org:8443/path?a=1&b=2#top  ",
            "HTTP://LOCALHOST:3000/status",
            "https://127.0.0.1/health",
            "http://[::1]:8080/",
        ];

        for (const url of validUrls) {
            assert.equal(isValidHttpUrl(url), true, url);
        }
    });

    it("rejects non-http schemes, whitespace/control chars, missing hosts, and non-strings", () => {
        const invalidUrls = [
            "",
            "   \t\n ",
            "/relative/path",
            "example.com",
            "ftp://example.com/file",
            "javascript:alert(1)",
            "data:text/plain,hello",
            "file:///etc/passwd",
            "mailto:ops@example.com",
            "https://",
            "http://:8080",
            "https://example.com/with space",
            "https://example.com/line\nbreak",
            "https://example.com/tab\there",
            "https://example.com/null\x00byte",
            "https://example.com/ctrl\x1fchar",
            null as unknown as string,
            undefined as unknown as string,
            123 as unknown as string,
        ];

        for (const url of invalidUrls) {
            assert.equal(isValidHttpUrl(url), false, String(url));
        }
    });
});

describe("parseFeaturedCollections", () => {
    it("parses comma/whitespace strings and arrays, trimming and deduplicating in order", () => {
        assert.deepEqual(
            parseFeaturedCollections(" news, science \n tech\tnews , , arts "),
            ["news", "science", "tech", "arts"],
        );
        assert.deepEqual(
            parseFeaturedCollections([
                "  alpha ",
                "",
                "   ",
                "beta",
                "alpha",
                null as unknown as string,
                "gamma\t",
            ]),
            ["alpha", "beta", "gamma"],
        );
        assert.deepEqual(parseFeaturedCollections(""), []);
        assert.deepEqual(parseFeaturedCollections("  , \n\t "), []);
        assert.deepEqual(parseFeaturedCollections([]), []);
        assert.deepEqual(parseFeaturedCollections(null as unknown as string), []);
    });
});

describe("validateBrandingForm", () => {
    it("returns no errors for valid portal and login forms with blank or valid sourceCodeUrl", () => {
        assert.deepEqual(validateBrandingForm(makeValidBrandingForm()), []);
        assert.deepEqual(
            validateBrandingForm(
                makeValidBrandingForm({
                    homepage: "login",
                    sourceCodeUrl: "   ",
                }),
            ),
            [],
        );
    });

    it("detects empty siteName, empty titleTemplate, invalid homepage, and invalid sourceCodeUrl", () => {
        const cases: Array<{
            label: string;
            patch: Partial<BrandingFormInput>;
            expected: string[];
        }> = [
            {
                label: "blank siteName",
                patch: { siteName: "   " },
                expected: ["branding_empty_site_name"],
            },
            {
                label: "blank titleTemplate",
                patch: { titleTemplate: "\t\n" },
                expected: ["branding_empty_title_template"],
            },
            {
                label: "invalid homepage",
                patch: { homepage: "dashboard" },
                expected: ["branding_invalid_homepage"],
            },
            {
                label: "invalid sourceCodeUrl",
                patch: { sourceCodeUrl: "ftp://example.com/repo" },
                expected: ["branding_invalid_source_code_url"],
            },
            {
                label: "all fields invalid",
                patch: {
                    siteName: "",
                    titleTemplate: " ",
                    homepage: "PORTAL",
                    sourceCodeUrl: "not a url",
                },
                expected: [
                    "branding_empty_site_name",
                    "branding_empty_title_template",
                    "branding_invalid_homepage",
                    "branding_invalid_source_code_url",
                ],
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(
                validateBrandingForm(makeValidBrandingForm(tc.patch)),
                tc.expected,
                tc.label,
            );
        }
    });
});

describe("buildBrandingUpdate", () => {
    it("trims fields, parses featured collections, and includes non-empty sourceCodeUrl", () => {
        const payload = buildBrandingUpdate(
            makeValidBrandingForm({
                siteName: "  My Archive  ",
                titleTemplate: "  {page} | {siteName}  ",
                description: "  Desc  ",
                homepage: "login",
                portalIntro: "  Intro  ",
                footerText: "  Footer  ",
                sourceCodeUrl: "  https://git.example.org/repo  ",
                portalFeaturedCollections: " col-1, col-2\ncol-1 ",
            }),
        );

        assert.deepEqual(payload, {
            siteName: "My Archive",
            titleTemplate: "{page} | {siteName}",
            description: "Desc",
            homepage: "login",
            portalIntro: "Intro",
            footerText: "Footer",
            sourceCodeUrl: "https://git.example.org/repo",
            portalFeaturedCollections: ["col-1", "col-2"],
        });
    });

    it("omits sourceCodeUrl when blank so server retains existing value", () => {
        const payload = buildBrandingUpdate(
            makeValidBrandingForm({
                sourceCodeUrl: "   ",
                description: undefined as unknown as string,
                portalIntro: undefined as unknown as string,
                footerText: undefined as unknown as string,
            }),
        );

        assert.equal("sourceCodeUrl" in payload, false);
        assert.equal(payload.description, "");
        assert.equal(payload.portalIntro, "");
        assert.equal(payload.footerText, "");
    });

    it("throws first validation error code on invalid input", () => {
        const cases: Array<[Partial<BrandingFormInput>, string]> = [
            [{ siteName: "" }, "branding_empty_site_name"],
            [{ titleTemplate: "  " }, "branding_empty_title_template"],
            [{ homepage: "other" }, "branding_invalid_homepage"],
            [{ sourceCodeUrl: "javascript:alert(1)" }, "branding_invalid_source_code_url"],
        ];

        for (const [patch, expectedCode] of cases) {
            assert.throws(
                () => buildBrandingUpdate(makeValidBrandingForm(patch)),
                (err: unknown) => err instanceof Error && err.message === expectedCode,
            );
        }
    });
});

describe("validateBrandingAssetFile", () => {
    it("accepts valid sizes, extensions, and mime types across all asset kinds", () => {
        const validCases: Array<
            [BrandingAssetKind, number, string, string]
        > = [
            ["favicon", 1, "favicon.ico", "image/x-icon"],
            [
                "favicon",
                BRANDING_ASSET_LIMITS.favicon.maxBytes,
                "ICON.SVG",
                "image/svg+xml; charset=utf-8",
            ],
            ["logo", 1024, "logo.png", "image/png"],
            [
                "logo",
                BRANDING_ASSET_LIMITS.logo.maxBytes,
                "logo.webp",
                "application/octet-stream",
            ],
            ["logoDark", 2048, "dark-logo", "image/webp"],
            ["logoDark", 2048, "dark.svg", ""],
            ["displayFont", 4096, "font.woff2", "font/woff2"],
            [
                "displayFont",
                BRANDING_ASSET_LIMITS.displayFont.maxBytes,
                "font.otf",
                "application/x-font-opentype",
            ],
            ["displayFont", 4096, "font.ttf", "font/sfnt"],
        ];

        for (const [kind, size, filename, mime] of validCases) {
            assert.deepEqual(
                validateBrandingAssetFile(kind, size, filename, mime),
                [],
                `${kind}:${filename}:${mime}`,
            );
        }
    });

    it("rejects invalid kind, empty/oversized files, and invalid extension or mime type", () => {
        assert.deepEqual(
            validateBrandingAssetFile(
                "banner" as BrandingAssetKind,
                100,
                "banner.png",
                "image/png",
            ),
            ["branding_asset_invalid_kind"],
        );

        const cases: Array<{
            label: string;
            args: [BrandingAssetKind, number, string, string];
            expected: string[];
        }> = [
            {
                label: "zero bytes",
                args: ["logo", 0, "logo.png", "image/png"],
                expected: ["branding_asset_empty"],
            },
            {
                label: "negative bytes",
                args: ["logo", -5, "logo.png", "image/png"],
                expected: ["branding_asset_empty"],
            },
            {
                label: "NaN bytes",
                args: ["logo", Number.NaN, "logo.png", "image/png"],
                expected: ["branding_asset_empty"],
            },
            {
                label: "oversized favicon",
                args: [
                    "favicon",
                    BRANDING_ASSET_LIMITS.favicon.maxBytes + 1,
                    "favicon.png",
                    "image/png",
                ],
                expected: ["branding_asset_too_large"],
            },
            {
                label: "oversized displayFont",
                args: [
                    "displayFont",
                    BRANDING_ASSET_LIMITS.displayFont.maxBytes + 1,
                    "font.woff2",
                    "font/woff2",
                ],
                expected: ["branding_asset_too_large"],
            },
            {
                label: "disallowed extension for favicon (webp)",
                args: ["favicon", 1024, "icon.webp", "image/webp"],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "disallowed extension even when mime valid",
                args: ["logo", 1024, "logo.jpg", "image/png"],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "valid extension with disallowed mime",
                args: ["logo", 1024, "logo.png", "image/jpeg"],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "no extension and generic octet-stream mime",
                args: ["logo", 1024, "logo", "application/octet-stream"],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "dotfile treated as having no extension and empty mime",
                args: ["logo", 1024, ".png", ""],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "trailing dot filename and empty mime",
                args: ["logo", 1024, "logo.", ""],
                expected: ["branding_asset_invalid_type"],
            },
            {
                label: "empty and invalid type combined",
                args: ["logo", 0, "logo.exe", "application/x-msdownload"],
                expected: ["branding_asset_empty", "branding_asset_invalid_type"],
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(
                validateBrandingAssetFile(...tc.args),
                tc.expected,
                tc.label,
            );
        }
    });
});

describe("formatBrandTitle", () => {
    it("formats templates, handles empty templates/pages, and prevents double-interpolation", () => {
        const cases: Array<[string, string, string, string]> = [
            ["Collections", "Archive", "{page} – {siteName}", "Collections – Archive"],
            ["  Home  ", "  Archive  ", "  {page} | {siteName}  ", "Home | Archive"],
            ["{siteName}", "Archive", "{page} - {siteName}", "{siteName} - Archive"],
            ["{page}", "Archive", "{siteName}: {page}", "Archive: {page}"],
            ["Collections", "Archive", "", "Collections – Archive"],
            ["Collections", "", "", "Collections"],
            ["", "Archive", "", "Archive"],
            ["", "", "", ""],
            ["", "Archive", "{page} – {siteName}", "Archive"],
            ["   ", "", "{page} – {siteName} Portal", "–  Portal"],
        ];

        for (const [page, siteName, template, expected] of cases) {
            assert.equal(formatBrandTitle(page, siteName, template), expected);
        }
    });
});

describe("resolveBrandingAssetUrl", () => {
    it("returns null for null/undefined branding or missing asset info", () => {
        assert.equal(resolveBrandingAssetUrl(null, "logo"), null);
        assert.equal(resolveBrandingAssetUrl(undefined, "favicon"), null);
        assert.equal(
            resolveBrandingAssetUrl({} as BrandingSettingsOut, "displayFont"),
            null,
        );
    });

    it("resolves URLs following precedence: hash > directUrl > string/object meta", () => {
        const kinds: BrandingAssetKind[] = [
            "favicon",
            "logo",
            "logoDark",
            "displayFont",
        ];

        for (const kind of kinds) {
            const withHash = {
                [`${kind}Hash`]: " abc+123 ",
                [`${kind}Url`]: "https://cdn.example.com/ignored",
                [kind]: "https://cdn.example.com/ignored2",
            } as unknown as BrandingSettingsOut;
            assert.equal(
                resolveBrandingAssetUrl(withHash, kind),
                `/api/sd/branding/${kind}?v=abc%2B123`,
            );

            const withDirectUrl = {
                [`${kind}Hash`]: "   ",
                [`${kind}Url`]: "  https://cdn.example.com/direct  ",
                [kind]: { url: "https://cdn.example.com/meta" },
            } as unknown as BrandingSettingsOut;
            assert.equal(
                resolveBrandingAssetUrl(withDirectUrl, kind),
                "https://cdn.example.com/direct",
            );

            const withStringField = {
                [kind]: "  /static/brand.png  ",
            } as unknown as BrandingSettingsOut;
            assert.equal(
                resolveBrandingAssetUrl(withStringField, kind),
                "/static/brand.png",
            );

            const withAssetsUrl = {
                assets: { [kind]: { url: "  /assets/file  " } },
            } as unknown as BrandingSettingsOut;
            assert.equal(
                resolveBrandingAssetUrl(withAssetsUrl, kind),
                "/assets/file",
            );

            const withAssetsMeta = {
                assets: { [kind]: { filename: "brand.svg", sizeBytes: 512 } },
            } as unknown as BrandingSettingsOut;
            assert.equal(
                resolveBrandingAssetUrl(withAssetsMeta, kind),
                `/api/sd/branding/${kind}`,
            );

            const withEmptyMeta = {
                [kind]: { url: "   ", filename: null, sizeBytes: 0, updatedAt: null },
            } as unknown as BrandingSettingsOut;
            assert.equal(resolveBrandingAssetUrl(withEmptyMeta, kind), null);
        }
    });
});

describe("parseAllowlistText / formatAllowlistText", () => {
    it("normalizes, lowercases, trims, and deduplicates allowlist entries", () => {
        assert.deepEqual(
            parseAllowlistText(" 10.0.0.0/8, Localhost \nLOCALHOST\r\n*.Example.COM,  "),
            ["10.0.0.0/8", "localhost", "*.example.com"],
        );
        assert.deepEqual(parseAllowlistText(" , \n \t "), []);
        assert.deepEqual(parseAllowlistText(null as unknown as string), []);

        assert.equal(
            formatAllowlistText([
                "  Api.Example.COM ",
                "",
                "   ",
                "api.example.com",
                null as unknown as string,
                "127.0.0.1",
            ]),
            "api.example.com\n127.0.0.1",
        );
        assert.equal(formatAllowlistText([]), "");
        assert.equal(formatAllowlistText(null as unknown as string[]), "");
    });
});

describe("validateSystemSettingsForm", () => {
    it("accepts DEFAULT_SYSTEM_SETTINGS and valid boundary values", () => {
        assert.deepEqual(validateSystemSettingsForm(cloneSystemSettings()), []);

        for (const pref of EXECUTOR_PREFERENCES) {
            const minForm = cloneSystemSettings({
                storage: {
                    highWatermarkPercent: 50,
                    nominalUnlimitedBytes: 1,
                    replicaCount: 0,
                    healthIntervalMinutes: 1,
                    quickCheckCron: " * * * * * ",
                    deepCheckMaxMBps: 1,
                    deleteSourceAfterDays: 0,
                    maxUploadBytes: 1,
                },
                scheduler: {
                    globalMaxConcurrent: 0,
                    executorPreference: pref,
                    k8sMaxConcurrent: 0,
                    leaseSeconds: 5,
                    heartbeatSeconds: 1,
                    offlineAfterSeconds: 5,
                    offlineGraceSeconds: 0,
                    pausedOfflineGraceSeconds: 0,
                    maxAttempts: 1,
                    retryBackoffSeconds: 0,
                },
                crawlerResources: {
                    defaultBrowserWindows: 1,
                    agentCpuPerBrowser: 0.25,
                    agentMemPerBrowser: 1,
                    minFreeDisk: 0,
                },
            });
            assert.deepEqual(validateSystemSettingsForm(minForm), [], pref);
        }

        const maxBoundaries = cloneSystemSettings({
            storage: {
                highWatermarkPercent: 100,
                replicaCount: "all",
                healthIntervalMinutes: 1440,
            },
        });
        assert.deepEqual(validateSystemSettingsForm(maxBoundaries), []);
    });

    it("detects invalid bounds, non-integers, blanks, and invalid enum values for every field", () => {
        const cases: Array<{
            label: string;
            form: SystemSettingsOut;
            expectedError: string;
        }> = [
            {
                label: "highWatermarkPercent < 50",
                form: cloneSystemSettings({ storage: { highWatermarkPercent: 49 } }),
                expectedError: "storage_invalid_high_watermark",
            },
            {
                label: "highWatermarkPercent > 100",
                form: cloneSystemSettings({ storage: { highWatermarkPercent: 101 } }),
                expectedError: "storage_invalid_high_watermark",
            },
            {
                label: "highWatermarkPercent float",
                form: cloneSystemSettings({ storage: { highWatermarkPercent: 75.5 } }),
                expectedError: "storage_invalid_high_watermark",
            },
            {
                label: "nominalUnlimitedBytes < 1",
                form: cloneSystemSettings({ storage: { nominalUnlimitedBytes: 0 } }),
                expectedError: "storage_invalid_nominal_unlimited",
            },
            {
                label: "replicaCount negative",
                form: cloneSystemSettings({ storage: { replicaCount: -1 } }),
                expectedError: "storage_invalid_replica_count",
            },
            {
                label: "replicaCount invalid string",
                form: cloneSystemSettings({
                    storage: { replicaCount: "two" as unknown as number },
                }),
                expectedError: "storage_invalid_replica_count",
            },
            {
                label: "healthIntervalMinutes < 1",
                form: cloneSystemSettings({ storage: { healthIntervalMinutes: 0 } }),
                expectedError: "storage_invalid_health_interval",
            },
            {
                label: "healthIntervalMinutes > 1440",
                form: cloneSystemSettings({ storage: { healthIntervalMinutes: 1441 } }),
                expectedError: "storage_invalid_health_interval",
            },
            {
                label: "quickCheckCron blank",
                form: cloneSystemSettings({ storage: { quickCheckCron: "   " } }),
                expectedError: "storage_invalid_quick_check_cron",
            },
            {
                label: "deepCheckMaxMBps < 1",
                form: cloneSystemSettings({ storage: { deepCheckMaxMBps: 0 } }),
                expectedError: "storage_invalid_deep_check_max_mbps",
            },
            {
                label: "deleteSourceAfterDays < 0",
                form: cloneSystemSettings({ storage: { deleteSourceAfterDays: -1 } }),
                expectedError: "storage_invalid_delete_source_days",
            },
            {
                label: "maxUploadBytes < 1",
                form: cloneSystemSettings({ storage: { maxUploadBytes: 0 } }),
                expectedError: "storage_invalid_max_upload_bytes",
            },
            {
                label: "globalMaxConcurrent < 0",
                form: cloneSystemSettings({ scheduler: { globalMaxConcurrent: -1 } }),
                expectedError: "scheduler_invalid_global_max_concurrent",
            },
            {
                label: "executorPreference invalid",
                form: cloneSystemSettings({
                    scheduler: {
                        executorPreference: "hybrid" as unknown as ExecutorPreference,
                    },
                }),
                expectedError: "scheduler_invalid_executor_preference",
            },
            {
                label: "k8sMaxConcurrent float",
                form: cloneSystemSettings({ scheduler: { k8sMaxConcurrent: 1.5 } }),
                expectedError: "scheduler_invalid_k8s_max_concurrent",
            },
            {
                label: "leaseSeconds < 5",
                form: cloneSystemSettings({ scheduler: { leaseSeconds: 4 } }),
                expectedError: "scheduler_invalid_lease_seconds",
            },
            {
                label: "heartbeatSeconds < 1",
                form: cloneSystemSettings({ scheduler: { heartbeatSeconds: 0 } }),
                expectedError: "scheduler_invalid_heartbeat_seconds",
            },
            {
                label: "offlineAfterSeconds < 5",
                form: cloneSystemSettings({ scheduler: { offlineAfterSeconds: 4 } }),
                expectedError: "scheduler_invalid_offline_after_seconds",
            },
            {
                label: "offlineGraceSeconds < 0",
                form: cloneSystemSettings({ scheduler: { offlineGraceSeconds: -1 } }),
                expectedError: "scheduler_invalid_offline_grace_seconds",
            },
            {
                label: "pausedOfflineGraceSeconds < 0",
                form: cloneSystemSettings({
                    scheduler: { pausedOfflineGraceSeconds: -1 },
                }),
                expectedError: "scheduler_invalid_paused_offline_grace_seconds",
            },
            {
                label: "maxAttempts < 1",
                form: cloneSystemSettings({ scheduler: { maxAttempts: 0 } }),
                expectedError: "scheduler_invalid_max_attempts",
            },
            {
                label: "retryBackoffSeconds < 0",
                form: cloneSystemSettings({ scheduler: { retryBackoffSeconds: -1 } }),
                expectedError: "scheduler_invalid_retry_backoff_seconds",
            },
            {
                label: "defaultBrowserWindows < 1",
                form: cloneSystemSettings({
                    crawlerResources: { defaultBrowserWindows: 0 },
                }),
                expectedError: "crawler_invalid_browser_windows",
            },
            {
                label: "agentCpuPerBrowser 0",
                form: cloneSystemSettings({
                    crawlerResources: { agentCpuPerBrowser: 0 },
                }),
                expectedError: "crawler_invalid_agent_cpu",
            },
            {
                label: "agentCpuPerBrowser NaN",
                form: cloneSystemSettings({
                    crawlerResources: { agentCpuPerBrowser: Number.NaN },
                }),
                expectedError: "crawler_invalid_agent_cpu",
            },
            {
                label: "agentCpuPerBrowser Infinity",
                form: cloneSystemSettings({
                    crawlerResources: {
                        agentCpuPerBrowser: Number.POSITIVE_INFINITY,
                    },
                }),
                expectedError: "crawler_invalid_agent_cpu",
            },
            {
                label: "agentMemPerBrowser < 1",
                form: cloneSystemSettings({
                    crawlerResources: { agentMemPerBrowser: 0 },
                }),
                expectedError: "crawler_invalid_agent_mem",
            },
            {
                label: "minFreeDisk < 0",
                form: cloneSystemSettings({ crawlerResources: { minFreeDisk: -1 } }),
                expectedError: "crawler_invalid_min_free_disk",
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(
                validateSystemSettingsForm(tc.form),
                [tc.expectedError],
                tc.label,
            );
        }
    });
});

describe("buildSystemSettingsUpdate", () => {
    it("normalizes allowlists, cron, optional crawler strings, and booleans without mutating input", () => {
        const input = cloneSystemSettings({
            storage: {
                quickCheckCron: "  0 4 * * 1  ",
                deepCheckNewUploads: 1 as unknown as boolean,
            },
            security: {
                privateEndpointAllowlist: [" 10.0.0.0/8 ", "", "LOCALHOST", "localhost"],
                storageEndpointAllowlist: ["  S3.Example.com  ", "s3.example.com"],
                requireHttpsForAgents: 0 as unknown as boolean,
            },
            scheduler: {
                k8sExecutorEnabled: 0 as unknown as boolean,
                dispatchPaused: 1 as unknown as boolean,
            },
            crawlerResources: {
                k8sCrawlerCpu: "  1500m  ",
                k8sCrawlerMemory: "   ",
            },
        });

        const result = buildSystemSettingsUpdate(input);

        assert.equal(result.storage.quickCheckCron, "0 4 * * 1");
        assert.equal(result.storage.deepCheckNewUploads, true);
        assert.deepEqual(result.security.privateEndpointAllowlist, [
            "10.0.0.0/8",
            "localhost",
        ]);
        assert.deepEqual(result.security.storageEndpointAllowlist, [
            "s3.example.com",
        ]);
        assert.equal(result.security.requireHttpsForAgents, false);
        assert.equal(result.scheduler.k8sExecutorEnabled, false);
        assert.equal(result.scheduler.dispatchPaused, true);
        assert.equal(result.crawlerResources.k8sCrawlerCpu, "1500m");
        assert.equal(result.crawlerResources.k8sCrawlerMemory, null);
        assert.deepEqual(input.security.privateEndpointAllowlist, [
            " 10.0.0.0/8 ",
            "",
            "LOCALHOST",
            "localhost",
        ]);
    });

    it("throws first validation error on invalid settings", () => {
        assert.throws(
            () =>
                buildSystemSettingsUpdate(
                    cloneSystemSettings({ storage: { highWatermarkPercent: 10 } }),
                ),
            (err: unknown) =>
                err instanceof Error &&
                err.message === "storage_invalid_high_watermark",
        );

        assert.throws(
            () =>
                buildSystemSettingsUpdate(
                    cloneSystemSettings({
                        crawlerResources: { agentCpuPerBrowser: -0.5 },
                    }),
                ),
            (err: unknown) =>
                err instanceof Error && err.message === "crawler_invalid_agent_cpu",
        );
    });
});
