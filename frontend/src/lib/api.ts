import type {
  AnalyticsSummary,
  ApiAttempt,
  ApiEvent,
  AttemptStatus,
  ConsoleAttemptPageResponse,
  EventCreateInput,
  EventPageResponse,
  EventSort,
  HealthResponse,
  ReadyResponse,
  SystemInfo,
  TimeRange,
} from "@/lib/types";

const ENV_API_BASE_URL = process.env.NEXT_PUBLIC_RELAYGRID_API_URL?.trim() ?? "";

function isLocalHostname(hostname: string): boolean {
  return hostname === "localhost" || hostname === "127.0.0.1" || hostname === "[::1]";
}

export const DEFAULT_API_BASE_URL = ENV_API_BASE_URL;

const STORAGE_BASE_URL_KEY = "relaygrid.api_base_url";
let inMemoryApiKey = "";

function normalizeHttpBaseUrl(raw: string): string | null {
  try {
    const parsed = new URL(raw.trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    const cleanPath = parsed.pathname.replace(/\/+$/, "");
    return `${parsed.origin}${cleanPath}`;
  } catch {
    return null;
  }
}

export function getDefaultApiBaseUrl(): string {
  const configured = normalizeHttpBaseUrl(ENV_API_BASE_URL);
  if (configured) return configured;
  if (typeof window !== "undefined" && isLocalHostname(window.location.hostname)) {
    return "http://localhost:8001";
  }
  return "";
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly requestId?: string;
  readonly code?: string;

  constructor(status: number, detail: string, requestId?: string, code?: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.requestId = requestId;
    this.code = code;
  }
}

export function getApiBaseUrl(): string {
  const fallback = getDefaultApiBaseUrl();
  if (typeof window === "undefined") return fallback;
  const stored = window.localStorage.getItem(STORAGE_BASE_URL_KEY);
  return (stored ? normalizeHttpBaseUrl(stored) : null) ?? fallback;
}

export function setApiBaseUrl(url: string): void {
  if (typeof window === "undefined") return;
  const fallback = getDefaultApiBaseUrl();
  const clean = normalizeHttpBaseUrl(url);
  if (!clean || clean === fallback) {
    window.localStorage.removeItem(STORAGE_BASE_URL_KEY);
  } else {
    window.localStorage.setItem(STORAGE_BASE_URL_KEY, clean);
  }
}

export function isApiConfigured(): boolean {
  return getApiBaseUrl().length > 0;
}

export function getSessionApiKey(): string {
  return inMemoryApiKey;
}

export function setSessionApiKey(key: string): void {
  inMemoryApiKey = key;
}

function parseErrorResponse(
  body: unknown,
  fallback: string,
): { detail: string; code?: string; requestId?: string } {
  if (body && typeof body === "object" && "error" in body) {
    const err = (body as { error: unknown }).error;
    if (err && typeof err === "object") {
      const record = err as Record<string, unknown>;
      const code = typeof record.code === "string" ? record.code : undefined;
      const requestId = typeof record.request_id === "string" ? record.request_id : undefined;
      const details = record.details;
      if (Array.isArray(details) && details.length > 0) {
        const first = details[0];
        if (first && typeof first === "object" && "msg" in first) {
          return { detail: String((first as { msg: unknown }).msg), code, requestId };
        }
      }
      if (typeof record.message === "string" && record.message.trim()) {
        return { detail: record.message, code, requestId };
      }
      return { detail: fallback, code, requestId };
    }
  }
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return { detail };
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0];
      if (first && typeof first === "object" && "msg" in first) {
        return { detail: String((first as { msg: unknown }).msg) };
      }
    }
  }
  return { detail: fallback };
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  options: { includeAuth?: boolean; baseUrl?: string } = {},
): Promise<{ data: T; status: number; requestId?: string }> {
  const baseUrl = (options.baseUrl ?? getApiBaseUrl()).replace(/\/+$/, "");
  if (!baseUrl) {
    throw new ApiError(
      0,
      "Production API URL is not configured. Set NEXT_PUBLIC_RELAYGRID_API_URL in Vercel Environment Variables to your deployed HTTPS backend (see docs/deployment/production.md), or enter a backend URL in Settings.",
    );
  }
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (options.includeAuth !== false) {
    const key = getSessionApiKey();
    if (key && !headers.has("X-API-Key")) {
      headers.set("X-API-Key", key);
    }
  }

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, { ...init, headers });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    const isHttpsToLocalHttp =
      typeof window !== "undefined" &&
      window.location.protocol === "https:" &&
      /^http:\/\/(localhost|127\.0\.0\.1|\[::1\])(:|\/|$)/i.test(baseUrl);
    const detail = isHttpsToLocalHttp
      ? `Cannot call local HTTP API (${baseUrl}) from this HTTPS page (${window.location.origin}). Browsers block HTTPS → localhost requests via Private Network Access / Mixed Content. Open the local frontend (e.g. http://localhost:3001) or set NEXT_PUBLIC_RELAYGRID_API_URL to a public HTTPS backend.`
      : `Unable to reach RelayGrid API at ${baseUrl}. Ensure the API is running on that port (uvicorn app.receiver.main:app --port 8001 or docker compose up -d) and allows this origin in RELAYGRID_CORS_ORIGINS.`;
    throw new ApiError(0, detail);
  }

  const requestId = response.headers.get("X-Request-ID") ?? undefined;
  let parsed: unknown = null;
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      parsed = await response.json();
    } catch {
      parsed = null;
    }
  }

  if (!response.ok) {
    const fallback =
      response.status === 401
        ? "Authentication required. Configure your in-memory API key in Settings or enable RELAYGRID_AUTH_DISABLED=true for local development."
        : response.status === 503
          ? "RelayGrid API is reachable, but the database or schema is not ready. Run python -m app.db.migrate and verify PostgreSQL."
          : `RelayGrid API returned HTTP ${response.status}`;
    const parsedError = parseErrorResponse(parsed, fallback);
    throw new ApiError(
      response.status,
      parsedError.detail,
      requestId ?? parsedError.requestId,
      parsedError.code,
    );
  }

  return { data: parsed as T, status: response.status, requestId };
}

export async function checkHealth(baseUrl?: string, signal?: AbortSignal): Promise<HealthResponse> {
  const { data } = await request<HealthResponse>("/health", { signal }, { includeAuth: false, baseUrl });
  return data;
}

export async function checkReady(baseUrl?: string, signal?: AbortSignal): Promise<ReadyResponse> {
  const { data } = await request<ReadyResponse>("/ready", { signal }, { includeAuth: false, baseUrl });
  return data;
}

export async function getSystemInfo(signal?: AbortSignal): Promise<SystemInfo> {
  const { data } = await request<SystemInfo>("/v1/system/info", { signal });
  return data;
}

export async function createEvent(
  input: EventCreateInput,
  options: { idempotencyKey?: string; requestId?: string } = {},
): Promise<{ event: ApiEvent; duplicate: boolean; requestId?: string }> {
  const headers: Record<string, string> = {};
  if (options.idempotencyKey?.trim()) headers["Idempotency-Key"] = options.idempotencyKey.trim();
  if (options.requestId?.trim()) headers["X-Request-ID"] = options.requestId.trim();
  const { data, status, requestId } = await request<ApiEvent>("/v1/events", {
    method: "POST",
    body: JSON.stringify(input),
    headers,
  });
  return { event: data, duplicate: status === 200, requestId };
}

export async function listEvents(
  options: {
    limit?: number;
    offset?: number;
    cursor?: string;
    status?: string;
    eventType?: string;
    q?: string;
    createdAfter?: string;
    createdBefore?: string;
    sort?: EventSort;
  } = {},
  signal?: AbortSignal,
): Promise<EventPageResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.cursor) params.set("cursor", options.cursor);
  if (options.status) params.set("status", options.status);
  if (options.eventType) params.set("event_type", options.eventType);
  if (options.q?.trim()) params.set("q", options.q.trim());
  if (options.createdAfter) params.set("created_after", options.createdAfter);
  if (options.createdBefore) params.set("created_before", options.createdBefore);
  if (options.sort && options.sort !== "newest") params.set("sort", options.sort);
  const query = params.size ? `?${params.toString()}` : "";
  const { data } = await request<EventPageResponse>(`/v1/events${query}`, { signal });
  return data;
}

export async function getEvent(id: string, signal?: AbortSignal): Promise<ApiEvent> {
  const { data } = await request<ApiEvent>(`/v1/events/${encodeURIComponent(id)}`, { signal });
  return data;
}

export async function replayEvent(id: string): Promise<ApiEvent> {
  const { data } = await request<ApiEvent>(`/v1/events/${encodeURIComponent(id)}/replay`, {
    method: "POST",
  });
  return data;
}

export async function listAttempts(id: string, signal?: AbortSignal): Promise<ApiAttempt[]> {
  const { data } = await request<ApiAttempt[]>(
    `/v1/events/${encodeURIComponent(id)}/attempts`,
    { signal },
  );
  return data;
}

export async function listAllAttempts(
  options: { limit?: number; offset?: number; cursor?: string; status?: AttemptStatus } = {},
  signal?: AbortSignal,
): Promise<ConsoleAttemptPageResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.cursor) params.set("cursor", options.cursor);
  if (options.status) params.set("status", options.status);
  const query = params.size ? `?${params.toString()}` : "";
  const { data } = await request<ConsoleAttemptPageResponse>(`/v1/attempts${query}`, { signal });
  return data;
}

export async function getAnalyticsSummary(
  range: TimeRange = "24h",
  signal?: AbortSignal,
): Promise<AnalyticsSummary> {
  const { data } = await request<AnalyticsSummary>(
    `/v1/analytics/summary?range=${encodeURIComponent(range)}`,
    { signal },
  );
  return data;
}
