import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  ApiError,
  RelayGridApiError,
  isAbortError,
  listEvents,
  parseApiErrorResponse,
  setSessionApiKey,
} from "./api";

describe("parseApiErrorResponse", () => {
  it("parses a canonical 401 envelope and preserves code and request_id", () => {
    const parsed = parseApiErrorResponse(
      {
        error: {
          code: "unauthorized",
          message: "Invalid or missing API key",
          request_id: "req-401-abc",
        },
      },
      401,
      "req-401-abc",
    );

    assert.equal(parsed.detail, "Invalid or missing API key");
    assert.equal(parsed.code, "unauthorized");
    assert.equal(parsed.requestId, "req-401-abc");
    assert.deepEqual(parsed.details, []);
  });

  it("parses canonical 422 validation details and strips unexpected fields", () => {
    const parsed = parseApiErrorResponse(
      {
        error: {
          code: "validation_error",
          message: "Request validation failed",
          request_id: "req-422-body",
          details: [
            {
              loc: ["body", "payload"],
              msg: "Field required",
              type: "missing",
              input: "secret-value-should-not-leak",
              ctx: { stack: "trace" },
            },
            {
              loc: ["query", "limit", { bad: true }],
              msg: "Input should be less than or equal to 200",
              type: "less_than_equal",
            },
            {
              loc: ["body", "ignored"],
              msg: "   ",
              type: "empty_msg",
            },
          ],
        },
      },
      422,
    );

    assert.equal(parsed.detail, "Request validation failed");
    assert.equal(parsed.code, "validation_error");
    assert.equal(parsed.requestId, "req-422-body");
    assert.deepEqual(parsed.details, [
      { loc: ["body", "payload"], msg: "Field required", type: "missing" },
      { loc: ["query", "limit"], msg: "Input should be less than or equal to 200", type: "less_than_equal" },
    ]);
  });

  it("falls back to X-Request-ID header when body is non-JSON or empty", () => {
    const parsed502 = parseApiErrorResponse(null, 502, "  gw-req-502  ");
    assert.equal(parsed502.detail, "Upstream gateway error while contacting RelayGrid API (HTTP 502).");
    assert.equal(parsed502.requestId, "gw-req-502");
    assert.equal(parsed502.code, undefined);
    assert.deepEqual(parsed502.details, []);

    const parsed504 = parseApiErrorResponse(undefined, 504, "gw-req-504");
    assert.equal(parsed504.detail, "Upstream gateway error while contacting RelayGrid API (HTTP 504).");
    assert.equal(parsed504.requestId, "gw-req-504");
  });

  it("prefers non-empty X-Request-ID header over body request_id", () => {
    const parsed = parseApiErrorResponse(
      {
        error: {
          code: "not_found",
          message: "Event not found",
          request_id: "body-req",
        },
      },
      404,
      "header-req",
    );
    assert.equal(parsed.requestId, "header-req");
    assert.equal(parsed.detail, "Event not found");
    assert.equal(parsed.code, "not_found");
  });

  it("falls back to body request_id when header is empty or whitespace", () => {
    const parsed = parseApiErrorResponse(
      {
        error: {
          code: "service_unavailable",
          message: "Database schema unavailable",
          request_id: "body-req-503",
        },
      },
      503,
      "   ",
    );
    assert.equal(parsed.requestId, "body-req-503");
    assert.equal(parsed.code, "service_unavailable");
  });

  it("handles legacy detail string and detail array responses", () => {
    const strParsed = parseApiErrorResponse({ detail: "Event not found" }, 404, "legacy-req");
    assert.equal(strParsed.detail, "Event not found");
    assert.equal(strParsed.requestId, "legacy-req");
    assert.deepEqual(strParsed.details, []);

    const arrParsed = parseApiErrorResponse(
      { detail: [{ loc: ["query", "offset"], msg: "Must be >= 0", type: "value_error" }] },
      422,
    );
    assert.equal(arrParsed.detail, "Request validation failed. Check your input and try again.");
    assert.deepEqual(arrParsed.details, [
      { loc: ["query", "offset"], msg: "Must be >= 0", type: "value_error" },
    ]);
  });

  it("provides useful fallback messages for 404, 500, and 503 without JSON body", () => {
    assert.equal(parseApiErrorResponse(null, 404).detail, "The requested resource was not found.");
    assert.equal(
      parseApiErrorResponse(null, 500).detail,
      "RelayGrid API encountered an internal server error.",
    );
    assert.match(parseApiErrorResponse(null, 503).detail, /database or schema is not ready/i);
  });
});

describe("RelayGridApiError", () => {
  it("keeps ApiError alias equivalent to RelayGridApiError and supports options or legacy args", () => {
    const modern = new RelayGridApiError(422, "Request validation failed", {
      requestId: "req-modern",
      code: "validation_error",
      details: [{ loc: ["body", "event_type"], msg: "Field required", type: "missing" }],
    });
    assert.equal(modern instanceof RelayGridApiError, true);
    assert.equal(modern instanceof ApiError, true);
    assert.equal(modern.name, "RelayGridApiError");
    assert.equal(modern.message, "Request validation failed");
    assert.equal(modern.detail, "Request validation failed");
    assert.equal(modern.requestId, "req-modern");
    assert.equal(modern.code, "validation_error");
    assert.equal(modern.details.length, 1);

    const legacy = new ApiError(404, "Event not found", "req-legacy", "not_found");
    assert.equal(legacy instanceof RelayGridApiError, true);
    assert.equal(legacy.requestId, "req-legacy");
    assert.equal(legacy.code, "not_found");
    assert.deepEqual(legacy.details, []);
  });
});

describe("isAbortError", () => {
  it("detects DOMException AbortError, plain AbortError, and aborted AbortSignal", () => {
    const domAbort = new DOMException("The operation was aborted.", "AbortError");
    assert.equal(isAbortError(domAbort), true);

    const plainAbort = new Error("Aborted");
    plainAbort.name = "AbortError";
    assert.equal(isAbortError(plainAbort), true);

    const controller = new AbortController();
    controller.abort();
    assert.equal(isAbortError(new Error("fetch failed"), controller.signal), true);

    assert.equal(isAbortError(new RelayGridApiError(500, "Server error")), false);
    assert.equal(isAbortError(new TypeError("Failed to fetch")), false);
    assert.equal(isAbortError(null), false);
  });
});

describe("request integration with stubbed fetch", () => {
  it("handles non-JSON 502 HTML without throwing SyntaxError and surfaces X-Request-ID", async () => {
    const originalFetch = globalThis.fetch;
    const originalEnv = process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
    process.env.NEXT_PUBLIC_RELAYGRID_API_URL = "http://localhost:8001";
    setSessionApiKey("super-secret-api-key");

    globalThis.fetch = async (input, init) => {
      assert.equal(String(input), "http://localhost:8001/v1/events?limit=10");
      assert.equal(new Headers(init?.headers).get("X-API-Key"), "super-secret-api-key");
      return new Response("<html><body>502 Bad Gateway</body></html>", {
        status: 502,
        headers: {
          "content-type": "text/html",
          "X-Request-ID": "proxy-502-id",
        },
      });
    };

    try {
      await assert.rejects(
        () => listEvents({ limit: 10 }),
        (err: unknown) => {
          assert.equal(err instanceof RelayGridApiError, true);
          const apiErr = err as RelayGridApiError;
          assert.equal(apiErr.status, 502);
          assert.equal(apiErr.requestId, "proxy-502-id");
          assert.equal(apiErr.detail.includes("super-secret-api-key"), false);
          return true;
        },
      );
    } finally {
      globalThis.fetch = originalFetch;
      setSessionApiKey("");
      if (originalEnv === undefined) delete process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
      else process.env.NEXT_PUBLIC_RELAYGRID_API_URL = originalEnv;
    }
  });

  it("handles malformed JSON 500 body gracefully", async () => {
    const originalFetch = globalThis.fetch;
    const originalEnv = process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
    process.env.NEXT_PUBLIC_RELAYGRID_API_URL = "http://localhost:8001";

    globalThis.fetch = async () =>
      new Response("{not-valid-json", {
        status: 500,
        headers: {
          "content-type": "application/json; charset=utf-8",
          "X-Request-ID": "bad-json-500",
        },
      });

    try {
      await assert.rejects(
        () => listEvents(),
        (err: unknown) => {
          assert.equal(err instanceof RelayGridApiError, true);
          const apiErr = err as RelayGridApiError;
          assert.equal(apiErr.status, 500);
          assert.equal(apiErr.requestId, "bad-json-500");
          assert.equal(apiErr.detail, "RelayGrid API encountered an internal server error.");
          return true;
        },
      );
    } finally {
      globalThis.fetch = originalFetch;
      if (originalEnv === undefined) delete process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
      else process.env.NEXT_PUBLIC_RELAYGRID_API_URL = originalEnv;
    }
  });

  it("rethrows AbortError without wrapping it in RelayGridApiError", async () => {
    const originalFetch = globalThis.fetch;
    const originalEnv = process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
    process.env.NEXT_PUBLIC_RELAYGRID_API_URL = "http://localhost:8001";
    const controller = new AbortController();

    globalThis.fetch = async (input, init) => {
      assert.equal(String(input), "http://localhost:8001/v1/events");
      assert.equal(init?.signal, controller.signal);
      controller.abort();
      throw new DOMException("The operation was aborted.", "AbortError");
    };

    try {
      await assert.rejects(
        () => listEvents({}, controller.signal),
        (err: unknown) => {
          assert.equal(err instanceof RelayGridApiError, false);
          assert.equal(isAbortError(err, controller.signal), true);
          return true;
        },
      );
    } finally {
      globalThis.fetch = originalFetch;
      if (originalEnv === undefined) delete process.env.NEXT_PUBLIC_RELAYGRID_API_URL;
      else process.env.NEXT_PUBLIC_RELAYGRID_API_URL = originalEnv;
    }
  });
});
