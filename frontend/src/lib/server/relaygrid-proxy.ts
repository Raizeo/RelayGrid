const PROXY_PREFIX = "/api/relaygrid";
const DEFAULT_TIMEOUT_MS = 10_000;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HOST_HEADER_RE = /^(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::\d{1,5})?$/;
const ENCODED_TRAVERSAL_RE = /%2e|%2f|%5c|%00/i;

export const WRITES_ENABLED_HEADER = "X-RelayGrid-Writes-Enabled";

const FORWARDED_REQUEST_HEADERS = [
  "content-type",
  "accept",
  "x-request-id",
  "idempotency-key",
] as const;

const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "x-request-id",
] as const;

type RouteMethod = "GET" | "POST";

interface RouteRule {
  segments: ReadonlyArray<string | ":uuid">;
  methods: Readonly<Record<string, { write: boolean }>>;
}

export const PROXY_ALLOWLIST: ReadonlyArray<RouteRule> = [
  {
    segments: ["health"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["ready"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["v1", "system", "info"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["v1", "events"],
    methods: {
      GET: { write: false },
      POST: { write: true },
    },
  },
  {
    segments: ["v1", "events", ":uuid"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["v1", "events", ":uuid", "attempts"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["v1", "events", ":uuid", "replay"],
    methods: { POST: { write: true } },
  },
  {
    segments: ["v1", "attempts"],
    methods: { GET: { write: false } },
  },
  {
    segments: ["v1", "analytics", "summary"],
    methods: { GET: { write: false } },
  },
];

export interface ProxyEnv {
  RELAYGRID_API_URL?: string;
  RELAYGRID_API_KEY?: string;
  RELAYGRID_PROXY_ALLOW_WRITES?: string;
  [key: string]: string | undefined;
}

export interface ProxyOptions {
  env?: ProxyEnv;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

export function isProxyWritesAllowed(env: ProxyEnv = process.env): boolean {
  return env.RELAYGRID_PROXY_ALLOW_WRITES?.trim().toLowerCase() === "true";
}

export function resolveUpstreamBaseUrl(env: ProxyEnv = process.env): string | null {
  const raw = env.RELAYGRID_API_URL?.trim() ?? "";
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (parsed.search || parsed.hash) return null;
    const cleanPath = parsed.pathname.replace(/\/+$/, "");
    return `${parsed.origin}${cleanPath}`;
  } catch {
    return null;
  }
}

function buildBaseHeaders(writesAllowed: boolean, extra?: HeadersInit): Headers {
  const headers = new Headers(extra);
  headers.set("Cache-Control", "no-store");
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set(WRITES_ENABLED_HEADER, writesAllowed ? "true" : "false");
  return headers;
}

function jsonError(
  status: number,
  detail: string,
  writesAllowed: boolean,
  extraHeaders?: HeadersInit,
): Response {
  const headers = buildBaseHeaders(writesAllowed, extraHeaders);
  headers.set("Content-Type", "application/json");
  return new Response(JSON.stringify({ detail }), { status, headers });
}

function hasUnsafeSegment(segment: string): boolean {
  if (!segment || segment === "." || segment === "..") return true;
  if (segment.includes("..") || segment.includes("/") || segment.includes("\\") || segment.includes("\0")) {
    return true;
  }
  if (ENCODED_TRAVERSAL_RE.test(segment)) return true;
  return false;
}

export function validateProxyPath(rawPathname: string, paramsPath: string[]): string[] | null {
  if (!rawPathname.startsWith(`${PROXY_PREFIX}/`)) return null;
  const rawSubpath = rawPathname.slice(PROXY_PREFIX.length + 1);
  if (!rawSubpath || rawSubpath.endsWith("/") || rawSubpath.includes("//")) return null;
  if (rawSubpath.includes("\\") || rawSubpath.includes("\0") || rawSubpath.includes("..")) return null;
  if (ENCODED_TRAVERSAL_RE.test(rawSubpath)) return null;

  const rawSegments = rawSubpath.split("/");
  if (rawSegments.length === 0 || rawSegments.length !== paramsPath.length) return null;

  for (let i = 0; i < rawSegments.length; i += 1) {
    const rawSeg = rawSegments[i];
    const paramSeg = paramsPath[i];
    if (hasUnsafeSegment(rawSeg) || hasUnsafeSegment(paramSeg)) return null;
    if (rawSeg !== paramSeg) return null;
  }

  return rawSegments;
}

function matchRoute(segments: string[]): RouteRule | null {
  for (const rule of PROXY_ALLOWLIST) {
    if (rule.segments.length !== segments.length) continue;
    let matches = true;
    for (let i = 0; i < rule.segments.length; i += 1) {
      const expected = rule.segments[i];
      const actual = segments[i];
      if (expected === ":uuid") {
        if (!UUID_RE.test(actual)) {
          matches = false;
          break;
        }
      } else if (expected !== actual) {
        matches = false;
        break;
      }
    }
    if (matches) return rule;
  }
  return null;
}

function getExpectedOrigin(request: Request, requestUrl: URL): string {
  const rawHost = request.headers.get("host")?.trim();
  const rawProto = request.headers.get("x-forwarded-proto")?.split(",")[0]?.trim().toLowerCase();
  const protocol = rawProto === "https" || rawProto === "http" ? `${rawProto}:` : requestUrl.protocol;
  if (rawHost && HOST_HEADER_RE.test(rawHost)) {
    return `${protocol}//${rawHost}`.toLowerCase();
  }
  return requestUrl.origin.toLowerCase();
}

export function isSameOriginWrite(request: Request, requestUrl: URL): boolean {
  const secFetchSite = request.headers.get("sec-fetch-site")?.trim().toLowerCase();
  if (secFetchSite && secFetchSite !== "same-origin") {
    return false;
  }

  const origin = request.headers.get("origin")?.trim();
  if (!origin || origin === "null") {
    return false;
  }

  try {
    const parsed = new URL(origin);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
    if (parsed.origin !== origin) return false;
    return parsed.origin.toLowerCase() === getExpectedOrigin(request, requestUrl);
  } catch {
    return false;
  }
}

export async function proxyRelayGridRequest(
  request: Request,
  pathSegments: string[],
  options: ProxyOptions = {},
): Promise<Response> {
  if (typeof window !== "undefined") {
    throw new Error("relaygrid-proxy is server-only and must not be imported in client code.");
  }

  const env = options.env ?? process.env;
  const fetchImpl = options.fetchImpl ?? fetch;
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const writesAllowed = isProxyWritesAllowed(env);

  let requestUrl: URL;
  try {
    requestUrl = new URL(request.url);
  } catch {
    return jsonError(400, "Invalid request URL.", writesAllowed);
  }

  const validatedSegments = validateProxyPath(requestUrl.pathname, pathSegments);
  if (!validatedSegments) {
    return jsonError(404, "Not found", writesAllowed);
  }

  const rule = matchRoute(validatedSegments);
  if (!rule) {
    return jsonError(404, "Not found", writesAllowed);
  }

  const method = request.method.toUpperCase() as RouteMethod;
  const methodRule = rule.methods[method];
  if (!methodRule) {
    const allow = Object.keys(rule.methods).join(", ");
    return jsonError(405, "Method not allowed", writesAllowed, { Allow: allow });
  }

  if (methodRule.write) {
    if (!writesAllowed) {
      return jsonError(
        403,
        "Write operations are disabled on this proxy. Set RELAYGRID_PROXY_ALLOW_WRITES=true to enable creating and replaying events.",
        writesAllowed,
      );
    }
    if (!isSameOriginWrite(request, requestUrl)) {
      return jsonError(403, "Cross-origin write request rejected.", writesAllowed);
    }
  }

  const upstreamBaseUrl = resolveUpstreamBaseUrl(env);
  if (!upstreamBaseUrl) {
    return jsonError(
      502,
      "RelayGrid backend URL is not configured on the server. Set RELAYGRID_API_URL.",
      writesAllowed,
    );
  }

  const upstreamHeaders = new Headers();
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value !== null) {
      upstreamHeaders.set(name, value);
    }
  }

  const apiKey = env.RELAYGRID_API_KEY?.trim();
  if (apiKey) {
    upstreamHeaders.set("X-API-Key", apiKey);
  }

  const upstreamUrl = `${upstreamBaseUrl}/${validatedSegments.join("/")}${requestUrl.search}`;

  let body: ArrayBuffer | undefined;
  if (method !== "GET") {
    const buffer = await request.arrayBuffer();
    if (buffer.byteLength > 0) {
      body = buffer;
    }
  }

  const controller = new AbortController();
  let timedOut = false;

  const onCallerAbort = () => {
    controller.abort(request.signal.reason);
  };

  if (request.signal.aborted) {
    controller.abort(request.signal.reason);
  } else {
    request.signal.addEventListener("abort", onCallerAbort, { once: true });
  }

  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort(new DOMException("Upstream request timed out", "TimeoutError"));
  }, timeoutMs);

  let upstreamResponse: Response;
  try {
    upstreamResponse = await fetchImpl(upstreamUrl, {
      method,
      headers: upstreamHeaders,
      body,
      cache: "no-store",
      redirect: "manual",
      signal: controller.signal,
    });
  } catch (error) {
    if (timedOut) {
      return jsonError(504, "RelayGrid API request timed out.", writesAllowed);
    }
    if (request.signal.aborted) {
      throw error;
    }
    return jsonError(502, "RelayGrid API is unreachable.", writesAllowed);
  } finally {
    clearTimeout(timer);
    request.signal.removeEventListener("abort", onCallerAbort);
  }

  if (upstreamResponse.status >= 300 && upstreamResponse.status < 400) {
    return jsonError(502, "RelayGrid API returned an unexpected redirect.", writesAllowed);
  }

  const responseHeaders = buildBaseHeaders(writesAllowed);
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = upstreamResponse.headers.get(name);
    if (value !== null) {
      responseHeaders.set(name, value);
    }
  }

  const status = upstreamResponse.status;
  const responseBody = status === 204 || status === 304 ? null : upstreamResponse.body;

  return new Response(responseBody, {
    status,
    statusText: upstreamResponse.statusText,
    headers: responseHeaders,
  });
}
