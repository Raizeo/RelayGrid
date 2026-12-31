import { describe, expect, it, vi } from "vitest";
import {
  WRITES_ENABLED_HEADER,
  isProxyWritesAllowed,
  proxyRelayGridRequest,
  resolveUpstreamBaseUrl,
  validateProxyPath,
} from "./relaygrid-proxy";

const VALID_UUID = "550e8400-e29b-41d4-a716-446655440000";
const BASE_ENV = {
  RELAYGRID_API_URL: "http://backend.internal:8001",
};

function makeRequest(
  pathWithQuery: string,
  init: RequestInit = {},
): Request {
  return new Request(`http://localhost:3000/api/relaygrid/${pathWithQuery}`, init);
}

function makePath(raw: string): string[] {
  return raw.split("?")[0].split("/");
}

function jsonResponse(body: unknown, status = 200, headers: HeadersInit = {}): Response {
  const merged = new Headers(headers);
  if (!merged.has("Content-Type")) merged.set("Content-Type", "application/json");
  return new Response(JSON.stringify(body), { status, headers: merged });
}

describe("resolveUpstreamBaseUrl", () => {
  it("normalizes trailing slashes and accepts http/https", () => {
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "https://api.example.com///" })).toBe(
      "https://api.example.com",
    );
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "http://127.0.0.1:8001/sub/" })).toBe(
      "http://127.0.0.1:8001/sub",
    );
  });

  it("rejects empty, invalid, credentialed, or query-bearing URLs", () => {
    expect(resolveUpstreamBaseUrl({})).toBeNull();
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "ftp://api.example.com" })).toBeNull();
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "https://user:pass@api.example.com" })).toBeNull();
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "https://api.example.com?foo=bar" })).toBeNull();
    expect(resolveUpstreamBaseUrl({ RELAYGRID_API_URL: "not-a-url" })).toBeNull();
  });
});

describe("validateProxyPath", () => {
  it("rejects traversal, encoded slashes, backslashes, double slashes, and mismatches", () => {
    expect(validateProxyPath("/api/relaygrid/v1/events/..", ["v1", "events", ".."])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1/events/%2e%2e", ["v1", "events", ".."])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1/events/a%2Fb", ["v1", "events", "a/b"])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1/events/a%5Cb", ["v1", "events", "a\\b"])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1//events", ["v1", "events"])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1/events/", ["v1", "events"])).toBeNull();
    expect(validateProxyPath("/api/relaygrid/v1/events", ["v1", "attempts"])).toBeNull();
    expect(validateProxyPath("/api/relaygrid", [])).toBeNull();
  });
});

describe("isProxyWritesAllowed", () => {
  it("only enables writes when RELAYGRID_PROXY_ALLOW_WRITES is true", () => {
    expect(isProxyWritesAllowed({})).toBe(false);
    expect(isProxyWritesAllowed({ RELAYGRID_PROXY_ALLOW_WRITES: "false" })).toBe(false);
    expect(isProxyWritesAllowed({ RELAYGRID_PROXY_ALLOW_WRITES: "1" })).toBe(false);
    expect(isProxyWritesAllowed({ RELAYGRID_PROXY_ALLOW_WRITES: "true" })).toBe(true);
    expect(isProxyWritesAllowed({ RELAYGRID_PROXY_ALLOW_WRITES: " TRUE " })).toBe(true);
  });
});

describe("allowlist and method rejection", () => {
  it("allows all documented GET endpoints and forwards query strings", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ ok: true }));
    const getPaths = [
      "health",
      "ready",
      "v1/system/info",
      "v1/events?limit=25&cursor=abc123",
      `v1/events/${VALID_UUID}`,
      `v1/events/${VALID_UUID}/attempts`,
      "v1/attempts?status=failed",
      "v1/analytics/summary?range=7d",
    ];

    for (const p of getPaths) {
      const res = await proxyRelayGridRequest(makeRequest(p), makePath(p), {
        env: BASE_ENV,
        fetchImpl: fetchMock,
      });
      expect(res.status, p).toBe(200);
      expect(res.headers.get("Cache-Control")).toBe("no-store");
      expect(res.headers.get(WRITES_ENABLED_HEADER)).toBe("false");
    }

    expect(fetchMock).toHaveBeenCalledTimes(getPaths.length);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://backend.internal:8001/v1/events?limit=25&cursor=abc123",
      expect.objectContaining({
        method: "GET",
        cache: "no-store",
        redirect: "manual",
      }),
    );
  });

  it("returns 404 for unknown paths, invalid UUIDs, and traversal attempts", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({}));
    const cases: Array<{ url: string; params: string[] }> = [
      { url: "http://localhost:3000/api/relaygrid/metrics", params: ["metrics"] },
      { url: "http://localhost:3000/api/relaygrid/webhooks/test", params: ["webhooks", "test"] },
      { url: "http://localhost:3000/api/relaygrid/v1/audit-logs", params: ["v1", "audit-logs"] },
      { url: "http://localhost:3000/api/relaygrid/v1/events/not-a-uuid", params: ["v1", "events", "not-a-uuid"] },
      { url: `http://localhost:3000/api/relaygrid/v1/events/${VALID_UUID}/extra`, params: ["v1", "events", VALID_UUID, "extra"] },
      { url: "http://localhost:3000/api/relaygrid/v1/events/..%2f..%2fhealth", params: ["v1", "events", "../../health"] },
      { url: "http://localhost:3000/api/relaygrid/v1/events/%2e%2e", params: ["v1", "events", ".."] },
      { url: `http://localhost:3000/api/relaygrid/v1/events/${VALID_UUID}%2freplay`, params: ["v1", "events", `${VALID_UUID}/replay`] },
      { url: "http://localhost:3000/api/relaygrid/v1/events/a%5cb", params: ["v1", "events", "a\\b"] },
      { url: "http://localhost:3000/api/relaygrid/v1/events/../../secret", params: ["v1", "events", "..", "..", "secret"] },
    ];

    for (const c of cases) {
      const res = await proxyRelayGridRequest(new Request(c.url), c.params, {
        env: BASE_ENV,
        fetchImpl: fetchMock,
      });
      expect(res.status, c.url).toBe(404);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("returns 405 with Allow header for disallowed methods on valid paths", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({}));
    const cases: Array<{ path: string; method: string; allow: string }> = [
      { path: "health", method: "POST", allow: "GET" },
      { path: "v1/events", method: "DELETE", allow: "GET, POST" },
      { path: "v1/events", method: "OPTIONS", allow: "GET, POST" },
      { path: `v1/events/${VALID_UUID}`, method: "PUT", allow: "GET" },
      { path: `v1/events/${VALID_UUID}/replay`, method: "GET", allow: "POST" },
      { path: "v1/analytics/summary", method: "HEAD", allow: "GET" },
    ];

    for (const c of cases) {
      const res = await proxyRelayGridRequest(
        makeRequest(c.path, { method: c.method }),
        makePath(c.path),
        { env: BASE_ENV, fetchImpl: fetchMock },
      );
      expect(res.status, `${c.method} ${c.path}`).toBe(405);
      expect(res.headers.get("Allow")).toBe(c.allow);
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("header handling and API key injection", () => {
  it("injects server X-API-Key, drops browser X-API-Key/cookies, and forwards only allowlisted headers", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () => jsonResponse({ items: [] }));
    const req = makeRequest("v1/events", {
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-Request-ID": "req-123",
        "Idempotency-Key": "idem-456",
        "X-API-Key": "browser-spoofed-key",
        Cookie: "session=secret-cookie",
        Authorization: "Bearer evil",
        "X-Custom-Header": "drop-me",
      },
    });

    await proxyRelayGridRequest(req, ["v1", "events"], {
      env: { ...BASE_ENV, RELAYGRID_API_KEY: "server-secret-key" },
      fetchImpl: fetchMock,
    });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = init.headers as Headers;
    expect(headers.get("X-API-Key")).toBe("server-secret-key");
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(headers.get("Accept")).toBe("application/json");
    expect(headers.get("X-Request-ID")).toBe("req-123");
    expect(headers.get("Idempotency-Key")).toBe("idem-456");
    expect(headers.get("Cookie")).toBeNull();
    expect(headers.get("Authorization")).toBeNull();
    expect(headers.get("X-Custom-Header")).toBeNull();
  });

  it("omits X-API-Key completely when RELAYGRID_API_KEY is unset or blank", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () => jsonResponse({ status: "healthy" }));
    const req = makeRequest("health", {
      headers: {
        "X-API-Key": "browser-supplied-key",
        Cookie: "foo=bar",
      },
    });

    await proxyRelayGridRequest(req, ["health"], {
      env: { ...BASE_ENV, RELAYGRID_API_KEY: "   " },
      fetchImpl: fetchMock,
    });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = init.headers as Headers;
    expect(headers.has("X-API-Key")).toBe(false);
    expect(headers.has("Cookie")).toBe(false);
  });
});

describe("write blocking and origin enforcement", () => {
  it("blocks POST create and replay when RELAYGRID_PROXY_ALLOW_WRITES is unset", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({}, 202));

    const createRes = await proxyRelayGridRequest(
      makeRequest("v1/events", {
        method: "POST",
        headers: { Origin: "http://localhost:3000", "Content-Type": "application/json" },
        body: JSON.stringify({ event_type: "test", payload: {} }),
      }),
      ["v1", "events"],
      { env: BASE_ENV, fetchImpl: fetchMock },
    );
    expect(createRes.status).toBe(403);
    expect(createRes.headers.get(WRITES_ENABLED_HEADER)).toBe("false");
    expect((await createRes.json()).detail).toContain("RELAYGRID_PROXY_ALLOW_WRITES");

    const replayRes = await proxyRelayGridRequest(
      makeRequest(`v1/events/${VALID_UUID}/replay`, {
        method: "POST",
        headers: { Origin: "http://localhost:3000" },
      }),
      ["v1", "events", VALID_UUID, "replay"],
      { env: BASE_ENV, fetchImpl: fetchMock },
    );
    expect(replayRes.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects POST requests with missing, null, or cross-site Origin even when writes are allowed", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({}, 202));
    const writeEnv = { ...BASE_ENV, RELAYGRID_PROXY_ALLOW_WRITES: "true" };

    const badHeaders: HeadersInit[] = [
      { "Content-Type": "application/json" },
      { Origin: "null", "Content-Type": "application/json" },
      { Origin: "https://evil.example", "Content-Type": "application/json" },
      { Origin: "http://localhost:3000", "Sec-Fetch-Site": "cross-site" },
      { Origin: "https://localhost:3000" },
    ];

    for (const headers of badHeaders) {
      const res = await proxyRelayGridRequest(
        makeRequest("v1/events", { method: "POST", headers, body: "{}" }),
        ["v1", "events"],
        { env: writeEnv, fetchImpl: fetchMock },
      );
      expect(res.status).toBe(403);
      expect(res.headers.get(WRITES_ENABLED_HEADER)).toBe("true");
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("allows same-origin POST when writes are enabled (including behind https reverse proxy)", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      jsonResponse({ id: VALID_UUID, status: "pending" }, 202, { "X-Request-ID": "req-up" }),
    );
    const writeEnv = {
      ...BASE_ENV,
      RELAYGRID_API_KEY: "secret",
      RELAYGRID_PROXY_ALLOW_WRITES: "true",
    };

    const req = new Request("http://127.0.0.1:3000/api/relaygrid/v1/events", {
      method: "POST",
      headers: {
        Host: "console.example.com",
        "X-Forwarded-Proto": "https",
        Origin: "https://console.example.com",
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
        "Idempotency-Key": "idem-1",
      },
      body: JSON.stringify({ event_type: "payment.succeeded", payload: { ok: true } }),
    });

    const res = await proxyRelayGridRequest(req, ["v1", "events"], {
      env: writeEnv,
      fetchImpl: fetchMock,
    });

    expect(res.status).toBe(202);
    expect(res.headers.get(WRITES_ENABLED_HEADER)).toBe("true");
    expect(res.headers.get("X-Request-ID")).toBe("req-up");
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((init.headers as Headers).get("X-API-Key")).toBe("secret");
    expect((init.headers as Headers).get("Idempotency-Key")).toBe("idem-1");
  });
});

describe("upstream status, errors, timeout, and abort propagation", () => {
  it("forwards upstream status, detail, and X-Request-ID verbatim", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ detail: "Event not found" }, 404, {
        "X-Request-ID": "upstream-req-9",
        "Set-Cookie": "should-not-leak=1",
      }),
    );

    const res = await proxyRelayGridRequest(
      makeRequest(`v1/events/${VALID_UUID}`),
      ["v1", "events", VALID_UUID],
      { env: BASE_ENV, fetchImpl: fetchMock },
    );

    expect(res.status).toBe(404);
    expect(res.headers.get("X-Request-ID")).toBe("upstream-req-9");
    expect(res.headers.get("Set-Cookie")).toBeNull();
    expect(await res.json()).toEqual({ detail: "Event not found" });
  });

  it("returns 502 when RELAYGRID_API_URL is unset or upstream fails or redirects", async () => {
    const missingEnvRes = await proxyRelayGridRequest(makeRequest("health"), ["health"], {
      env: {},
      fetchImpl: vi.fn(),
    });
    expect(missingEnvRes.status).toBe(502);

    const netFailRes = await proxyRelayGridRequest(makeRequest("health"), ["health"], {
      env: BASE_ENV,
      fetchImpl: vi.fn(async () => {
        throw new TypeError("connect ECONNREFUSED backend.internal:8001");
      }),
    });
    expect(netFailRes.status).toBe(502);
    const netFailBody = await netFailRes.json();
    expect(netFailBody.detail).not.toContain("backend.internal");

    const redirectRes = await proxyRelayGridRequest(makeRequest("health"), ["health"], {
      env: BASE_ENV,
      fetchImpl: vi.fn(
        async () => new Response(null, { status: 302, headers: { Location: "http://169.254.169.254" } }),
      ),
    });
    expect(redirectRes.status).toBe(502);
  });

  it("returns 504 on upstream timeout", async () => {
    const fetchMock = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(init.signal?.reason ?? new DOMException("Aborted", "AbortError"));
        });
      });
    });

    const res = await proxyRelayGridRequest(makeRequest("health"), ["health"], {
      env: BASE_ENV,
      fetchImpl: fetchMock,
      timeoutMs: 20,
    });

    expect(res.status).toBe(504);
    expect(await res.json()).toEqual({ detail: "RelayGrid API request timed out." });
  });

  it("propagates caller AbortSignal to upstream fetch", async () => {
    const callerController = new AbortController();
    let seenSignal: AbortSignal | undefined;

    const fetchMock = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
      seenSignal = init?.signal ?? undefined;
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("The operation was aborted.", "AbortError"));
        });
      });
    });

    const pending = proxyRelayGridRequest(
      makeRequest("v1/events", { signal: callerController.signal }),
      ["v1", "events"],
      { env: BASE_ENV, fetchImpl: fetchMock, timeoutMs: 5_000 },
    );

    callerController.abort();

    await expect(pending).rejects.toThrow();
    expect(seenSignal?.aborted).toBe(true);
  });
});
