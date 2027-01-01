import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  PROXY_BASE_PATH,
  WRITES_ENABLED_HEADER,
  checkHealth,
  createEvent,
  subscribeWritesEnabled,
} from "./api";

describe("frontend api client", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("calls the same-origin proxy with no-store and notifies writes header subscribers", async () => {
    const seen: boolean[] = [];
    const unsubscribe = subscribeWritesEnabled((enabled) => seen.push(enabled));

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ status: "healthy", database: "connected" }), {
        status: 200,
        headers: {
          "Content-Type": "application/json",
          [WRITES_ENABLED_HEADER]: "false",
        },
      }),
    );

    const data = await checkHealth();
    unsubscribe();

    expect(data).toEqual({ status: "healthy", database: "connected" });
    expect(seen).toEqual([false]);
    expect(fetchSpy).toHaveBeenCalledWith(
      `${PROXY_BASE_PATH}/health`,
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("forwards Idempotency-Key and X-Request-ID and detects duplicate 200 response", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "550e8400-e29b-41d4-a716-446655440000",
          event_type: "payment.succeeded",
          payload: {},
          status: "delivered",
          attempts: 1,
          created_at: "2027-01-01T00:00:00Z",
        }),
        {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "X-Request-ID": "req-abc",
          },
        },
      ),
    );

    const result = await createEvent(
      { event_type: "payment.succeeded", payload: {} },
      { idempotencyKey: "idem-1", requestId: "req-abc" },
    );

    expect(result.duplicate).toBe(true);
    expect(result.requestId).toBe("req-abc");
    const init = fetchSpy.mock.calls[0]?.[1] as RequestInit;
    const headers = init.headers as Headers;
    expect(headers.get("Idempotency-Key")).toBe("idem-1");
    expect(headers.get("X-Request-ID")).toBe("req-abc");
    expect(headers.has("X-API-Key")).toBe(false);
  });

  it("parses ApiError detail and X-Request-ID and rethrows AbortError", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Invalid or missing API key" }), {
        status: 401,
        headers: {
          "Content-Type": "application/json",
          "X-Request-ID": "req-401",
        },
      }),
    );

    await expect(checkHealth()).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      detail: "Invalid or missing API key",
      requestId: "req-401",
    } satisfies Partial<ApiError>);

    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new DOMException("Aborted", "AbortError"));
    await expect(checkHealth()).rejects.toMatchObject({ name: "AbortError" });
  });

  it("parses standardized upstream error envelopes including code and fallback request_id", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          error: {
            code: "event_not_found",
            message: "Event does not exist",
            request_id: "req-env-404",
          },
        }),
        {
          status: 404,
          headers: { "Content-Type": "application/json" },
        },
      ),
    );

    await expect(checkHealth()).rejects.toMatchObject({
      name: "ApiError",
      status: 404,
      detail: "Event does not exist",
      code: "event_not_found",
      requestId: "req-env-404",
    } satisfies Partial<ApiError>);
  });
});
