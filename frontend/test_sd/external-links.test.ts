import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
    EXTERNAL_LINK_CODE_MAX_LENGTH,
    EXTERNAL_LINK_LABEL_MAX_LENGTH,
    EXTERNAL_LINK_NOTE_MAX_LENGTH,
    EXTERNAL_LINK_URL_MAX_LENGTH,
    MAX_EXTERNAL_LINKS,
    normalizeExternalLinks,
    validateExternalLink,
    validateExternalLinks,
    type ExternalLink,
} from "../src/features/sd/branding-helpers.ts";

function makeValidLink(overrides: Partial<ExternalLink> = {}): ExternalLink {
    return {
        label: "Status Page",
        url: "https://status.example.org/health",
        ...overrides,
    };
}

describe("validateExternalLink", () => {
    it("accepts valid http/https links and exact length boundaries after trimming", () => {
        const maxUrlPrefix = "https://example.org/";
        const maxUrl =
            maxUrlPrefix +
            "a".repeat(EXTERNAL_LINK_URL_MAX_LENGTH - maxUrlPrefix.length);

        const validLinks: ExternalLink[] = [
            makeValidLink({ url: "http://example.org" }),
            makeValidLink({ url: "https://example.org:8443/docs?q=1#top" }),
            makeValidLink({
                label: `  ${"L".repeat(EXTERNAL_LINK_LABEL_MAX_LENGTH)}  `,
                url: `  ${maxUrl}  `,
                code: `  ${"C".repeat(EXTERNAL_LINK_CODE_MAX_LENGTH)}  `,
                note: `  ${"N".repeat(EXTERNAL_LINK_NOTE_MAX_LENGTH)}  `,
            }),
            makeValidLink({ code: null, note: undefined }),
            makeValidLink({ code: "   ", note: "\t\n" }),
        ];

        for (const link of validLinks) {
            assert.deepEqual(validateExternalLink(link), []);
        }
    });

    it("rejects empty or over-limit label, code, and note values", () => {
        const cases: Array<{
            label: string;
            link: ExternalLink;
            expected: string[];
        }> = [
            {
                label: "empty label",
                link: makeValidLink({ label: "" }),
                expected: ["external_link_label_required"],
            },
            {
                label: "whitespace label",
                link: makeValidLink({ label: "   \t\n " }),
                expected: ["external_link_label_required"],
            },
            {
                label: "non-string label",
                link: makeValidLink({ label: null as unknown as string }),
                expected: ["external_link_label_required"],
            },
            {
                label: "label exceeds max length",
                link: makeValidLink({
                    label: "L".repeat(EXTERNAL_LINK_LABEL_MAX_LENGTH + 1),
                }),
                expected: ["external_link_label_too_long"],
            },
            {
                label: "code exceeds max length",
                link: makeValidLink({
                    code: "C".repeat(EXTERNAL_LINK_CODE_MAX_LENGTH + 1),
                }),
                expected: ["external_link_code_too_long"],
            },
            {
                label: "note exceeds max length",
                link: makeValidLink({
                    note: "N".repeat(EXTERNAL_LINK_NOTE_MAX_LENGTH + 1),
                }),
                expected: ["external_link_note_too_long"],
            },
            {
                label: "multiple field errors on one link",
                link: {
                    label: " ",
                    url: "ftp://example.com",
                    code: "C".repeat(EXTERNAL_LINK_CODE_MAX_LENGTH + 1),
                    note: "N".repeat(EXTERNAL_LINK_NOTE_MAX_LENGTH + 1),
                },
                expected: [
                    "external_link_label_required",
                    "external_link_invalid_url",
                    "external_link_code_too_long",
                    "external_link_note_too_long",
                ],
            },
        ];

        for (const tc of cases) {
            assert.deepEqual(validateExternalLink(tc.link), tc.expected, tc.label);
        }
    });

    it("validates http/https scheme, whitespace/control chars, and URL max length", () => {
        const invalidUrls = [
            "",
            "   \t ",
            "/relative/path",
            "example.org",
            "ftp://example.org/archive",
            "javascript:alert(1)",
            "data:text/html,<script>",
            "file:///etc/passwd",
            "mailto:admin@example.org",
            "https://",
            "https://example.org/path with spaces",
            "https://example.org/tab\tchar",
            "https://example.org/newline\nchar",
            "https://example.org/cr\rchar",
            "https://example.org/nul\x00char",
            "https://example.org/ctrl\x1fchar",
            null as unknown as string,
        ];

        for (const badUrl of invalidUrls) {
            assert.deepEqual(
                validateExternalLink(makeValidLink({ url: badUrl })),
                ["external_link_invalid_url"],
                String(badUrl),
            );
        }

        const tooLongValidUrl =
            "https://example.org/" +
            "x".repeat(EXTERNAL_LINK_URL_MAX_LENGTH - "https://example.org/".length + 1);
        assert.deepEqual(
            validateExternalLink(makeValidLink({ url: tooLongValidUrl })),
            ["external_link_url_too_long"],
        );

        const tooLongInvalidUrl =
            "ftp://example.org/" +
            "x".repeat(EXTERNAL_LINK_URL_MAX_LENGTH - "ftp://example.org/".length + 1);
        assert.deepEqual(
            validateExternalLink(makeValidLink({ url: tooLongInvalidUrl })),
            ["external_link_url_too_long", "external_link_invalid_url"],
        );
    });
});

describe("validateExternalLinks", () => {
    it("accepts empty lists and up to MAX_EXTERNAL_LINKS valid links", () => {
        assert.deepEqual(validateExternalLinks([]), []);

        const maxLinks = Array.from({ length: MAX_EXTERNAL_LINKS }, (_, i) =>
            makeValidLink({ label: `Link ${i + 1}`, url: `https://example.org/${i + 1}` }),
        );
        assert.deepEqual(validateExternalLinks(maxLinks), []);
    });

    it("rejects non-array input and enforces MAX_EXTERNAL_LINKS", () => {
        assert.deepEqual(
            validateExternalLinks(null as unknown as ExternalLink[]),
            ["external_links_invalid"],
        );

        const elevenValid = Array.from({ length: MAX_EXTERNAL_LINKS + 1 }, (_, i) =>
            makeValidLink({ label: `Link ${i + 1}`, url: `https://example.org/${i + 1}` }),
        );
        assert.deepEqual(validateExternalLinks(elevenValid), [
            "external_links_too_many",
        ]);
    });

    it("deduplicates error codes across links and preserves first-seen order", () => {
        const links: ExternalLink[] = [
            makeValidLink({ label: " ", url: "https://example.org/1" }),
            makeValidLink({ label: "  ", url: "javascript:void(0)" }),
            makeValidLink({
                label: "Valid",
                url: "ftp://example.org/2",
                note: "N".repeat(EXTERNAL_LINK_NOTE_MAX_LENGTH + 1),
            }),
        ];

        assert.deepEqual(validateExternalLinks(links), [
            "external_link_label_required",
            "external_link_invalid_url",
            "external_link_note_too_long",
        ]);

        const tooManyWithErrors = Array.from(
            { length: MAX_EXTERNAL_LINKS + 1 },
            () => makeValidLink({ label: "" }),
        );
        assert.deepEqual(validateExternalLinks(tooManyWithErrors), [
            "external_links_too_many",
            "external_link_label_required",
        ]);
    });
});

describe("normalizeExternalLinks", () => {
    it("trims fields, omits blank/null/undefined optional fields, and leaves input untouched", () => {
        const input: ExternalLink[] = [
            {
                id: "  link-1  ",
                label: "  Docs  ",
                url: "  https://docs.example.org/guide  ",
                code: "  DOCS  ",
                note: "  Official documentation  ",
            },
            {
                id: "   ",
                label: "  Status  ",
                url: "  http://status.example.org  ",
                code: null,
                note: "\t\n ",
            },
            {
                label: "Blog",
                url: "https://blog.example.org",
            },
        ];
        const snapshot = structuredClone(input);

        const normalized = normalizeExternalLinks(input);

        assert.deepEqual(normalized, [
            {
                id: "link-1",
                label: "Docs",
                url: "https://docs.example.org/guide",
                code: "DOCS",
                note: "Official documentation",
            },
            {
                label: "Status",
                url: "http://status.example.org",
            },
            {
                label: "Blog",
                url: "https://blog.example.org",
            },
        ]);
        assert.equal("id" in normalized[1], false);
        assert.equal("code" in normalized[1], false);
        assert.equal("note" in normalized[1], false);
        assert.equal("id" in normalized[2], false);
        assert.equal("code" in normalized[2], false);
        assert.equal("note" in normalized[2], false);
        assert.deepEqual(input, snapshot);
        assert.deepEqual(normalizeExternalLinks([]), []);
    });

    it("accepts MAX_EXTERNAL_LINKS links and throws first validation error on invalid input", () => {
        const maxLinks = Array.from({ length: MAX_EXTERNAL_LINKS }, (_, i) => ({
            label: `  Link ${i + 1} `,
            url: ` https://example.org/${i + 1} `,
            code: i === 0 ? "  FIRST  " : "  ",
        }));
        const normalizedMax = normalizeExternalLinks(maxLinks);
        assert.equal(normalizedMax.length, MAX_EXTERNAL_LINKS);
        assert.equal(normalizedMax[0].code, "FIRST");
        assert.equal("code" in normalizedMax[1], false);

        const errorCases: Array<[string, ExternalLink[], string]> = [
            ["non-array", null as unknown as ExternalLink[], "external_links_invalid"],
            [
                "too many links",
                Array.from({ length: MAX_EXTERNAL_LINKS + 1 }, () => makeValidLink()),
                "external_links_too_many",
            ],
            [
                "empty label",
                [makeValidLink({ label: "  " })],
                "external_link_label_required",
            ],
            [
                "label too long",
                [makeValidLink({ label: "L".repeat(EXTERNAL_LINK_LABEL_MAX_LENGTH + 1) })],
                "external_link_label_too_long",
            ],
            [
                "invalid url",
                [makeValidLink({ url: "https://example.org/bad url" })],
                "external_link_invalid_url",
            ],
            [
                "code too long",
                [makeValidLink({ code: "C".repeat(EXTERNAL_LINK_CODE_MAX_LENGTH + 1) })],
                "external_link_code_too_long",
            ],
            [
                "note too long",
                [makeValidLink({ note: "N".repeat(EXTERNAL_LINK_NOTE_MAX_LENGTH + 1) })],
                "external_link_note_too_long",
            ],
        ];

        for (const [label, links, expectedCode] of errorCases) {
            assert.throws(
                () => normalizeExternalLinks(links),
                (err: unknown) => err instanceof Error && err.message === expectedCode,
                label,
            );
        }
    });
});
