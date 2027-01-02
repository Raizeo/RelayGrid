import type {
  AnalyticsSummary,
  ApiAttempt,
  ApiErrorDetail,
  ApiEvent,
  AttemptStatus,
  AuditAction,
  AuditLogPageResponse,
  ConsoleAttemptPageResponse,
  EventCreateInput,
  EventPageResponse,
  EventSort,
  HealthResponse,
  ReadyResponse,
  SystemInfo,
  TimeRange,
} from "./types";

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
  const configured = normalizeHttpBaseUrl(
    process.env.NEXT_PUBLIC_RELAYGRID_API_URL?.trim() ?? ENV_API_BASE_URL,
  );
  if (configured) return configured;
  if (typeof window !== "undefined" && isLocalHostname(window.location.hostname)) {
    return "http://localhost:8001";
  }
  return "";
}

export interface ParsedApiError {
  detail: string;
  code?: string;
  requestId?: string;
  details: ApiErrorDetail[];
}

export interface RelayGridApiErrorOptions {
  requestId?: string;
  code?: string;
  details?: ApiErrorDetail[];
}

function sanitizeRequestId(raw: unknown): string | undefined {
  if (typeof raw !== "string") return undefined;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 128) return undefined;
  return trimmed;
}

function sanitizeErrorDetails(raw: unknown): ApiErrorDetail[] {
  if (!Array.isArray(raw)) return [];
  const sanitized: ApiErrorDetail[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    const msg = typeof record.msg === "string" && record.msg.trim() ? record.msg.trim() : "";
    if (!msg) continue;
    const loc = Array.isArray(record.loc)
      ? record.loc.filter((part): part is string | number => typeof part === "string" || typeof part === "number")
      : [];
    const type = typeof record.type === "string" && record.type.trim() ? record.type.trim() : "value_error";
    sanitized.push({ loc, msg, type });
  }
  return sanitized;
}

function fallbackErrorMessage(status: number): string {
  switch (status) {
    case 401:
      return "Authentication required. Configure your in-memory API key in Settings or enable RELAYGRID_AUTH_DISABLED=true for local development.";
    case 404:
      return "The requested resource was not found.";
    case 422:
      return "Request validation failed. Check your input and try again.";
    case 500:
      return "RelayGrid API encountered an internal server error.";
    case 502:
    case 504:
      return `Upstream gateway error while contacting RelayGrid API (HTTP ${status}).`;
    case 503:
      return "RelayGrid API is reachable, but the database or schema is not ready. Run python -m app.db.migrate and verify PostgreSQL.";
    default:
      return `RelayGrid API returned HTTP ${status}`;
  }
}

export function isAbortError(error: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true;
  if (typeof error !== "object" || error === null) return false;
  return "name" in error && (error as { name?: unknown }).name === "AbortError";
}

export class RelayGridApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly requestId?: string;
  readonly code?: string;
  readonly details: ApiErrorDetail[];

  constructor(
    status: number,
    detail: string,
    options: string | RelayGridApiErrorOptions = {},
    code?: string,
  ) {
    super(detail);
    this.name = "RelayGridApiError";
    this.status = status;
    this.detail = detail;
    if (typeof options === "string") {
      this.requestId = sanitizeRequestId(options);
      this.code = typeof code === "string" && code.trim() ? code.trim() : undefined;
      this.details = [];
    } else {
      this.requestId = sanitizeRequestId(options.requestId);
      const rawCode = options.code ?? code;
      this.code = typeof rawCode === "string" && rawCode.trim() ? rawCode.trim() : undefined;
      this.details = options.details ?? [];
    }
  }
}

export { RelayGridApiError as ApiError };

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

export function parseApiErrorResponse(
  body: unknown,
  status: number,
  headerRequestId?: string | null,
): ParsedApiError {
  const fallback = fallbackErrorMessage(status);
  const safeHeaderRequestId = sanitizeRequestId(headerRequestId);

  if (body && typeof body === "object" && "error" in body) {
    const err = (body as { error: unknown }).error;
    if (err && typeof err === "object") {
      const record = err as Record<string, unknown>;
      const code = typeof record.code === "string" && record.code.trim() ? record.code.trim() : undefined;
      const bodyRequestId = sanitizeRequestId(record.request_id);
      const details = sanitizeErrorDetails(record.details);
      const message =
        typeof record.message === "string" && record.message.trim() ? record.message.trim() : undefined;
      return {
        detail: message ?? (details.length > 0 ? details[0].msg : fallback),
        code,
        requestId: safeHeaderRequestId ?? bodyRequestId,
        details,
      };
    }
  }

  if (body && typeof body === "object" && "detail" in body) {
    const rawDetail = (body as { detail: unknown }).detail;
    if (typeof rawDetail === "string" && rawDetail.trim()) {
      return {
        detail: rawDetail.trim(),
        requestId: safeHeaderRequestId,
        details: [],
      };
    }
    const details = sanitizeErrorDetails(rawDetail);
    if (details.length > 0) {
      return {
        detail: fallback,
        requestId: safeHeaderRequestId,
        details,
      };
    }
  }

  return {
    detail: fallback,
    requestId: safeHeaderRequestId,
    details: [],
  };
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  options: { includeAuth?: boolean; baseUrl?: string } = {},
): Promise<{ data: T; status: number; requestId?: string }> {
  const baseUrl = (options.baseUrl ?? getApiBaseUrl()).replace(/\/+$/, "");
  if (!baseUrl) {
    throw new RelayGridApiError(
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

  const signal = init.signal ?? undefined;
  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, { ...init, headers });
  } catch (error) {
    if (isAbortError(error, signal)) {
      throw error;
    }
    const isHttpsToLocalHttp =
      typeof window !== "undefined" &&
      window.location.protocol === "https:" &&
      /^http:\/\/(localhost|127\.0\.0\.1|\[::1\])(:|\/|$)/i.test(baseUrl);
    const detail = isHttpsToLocalHttp
      ? `Cannot call local HTTP API (${baseUrl}) from this HTTPS page (${window.location.origin}). Browsers block HTTPS → localhost requests via Private Network Access / Mixed Content. Open the local frontend (e.g. http://localhost:3001) or set NEXT_PUBLIC_RELAYGRID_API_URL to a public HTTPS backend.`
      : `Unable to reach RelayGrid API at ${baseUrl}. Ensure the API is running on that port (uvicorn app.receiver.main:app --port 8001 or docker compose up -d) and allows this origin in RELAYGRID_CORS_ORIGINS.`;
    throw new RelayGridApiError(0, detail);
  }

  const requestId = sanitizeRequestId(response.headers.get("X-Request-ID"));
  let parsed: unknown = null;
  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  if (contentType.includes("json")) {
    try {
      parsed = await response.json();
    } catch (error) {
      if (isAbortError(error, signal)) {
        throw error;
      }
      parsed = null;
    }
  }

  if (!response.ok) {
    const parsedError = parseApiErrorResponse(parsed, response.status, requestId);
    throw new RelayGridApiError(response.status, parsedError.detail, {
      requestId: parsedError.requestId,
      code: parsedError.code,
      details: parsedError.details,
    });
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
  options: { limit?: number; offset?: number; status?: AttemptStatus } = {},
  signal?: AbortSignal,
): Promise<ConsoleAttemptPageResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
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

export async function listAuditLogs(
  options: {
    limit?: number;
    offset?: number;
    action?: AuditAction;
    resourceId?: string;
    occurredAfter?: string;
    occurredBefore?: string;
  } = {},
  signal?: AbortSignal,
): Promise<AuditLogPageResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.action) params.set("action", options.action);
  if (options.resourceId?.trim()) params.set("resource_id", options.resourceId.trim());
  if (options.occurredAfter) params.set("occurred_after", options.occurredAfter);
  if (options.occurredBefore) params.set("occurred_before", options.occurredBefore);
  const query = params.size ? `?${params.toString()}` : "";
  const { data } = await request<AuditLogPageResponse>(`/v1/audit-logs${query}`, { signal });
  return data;
}
