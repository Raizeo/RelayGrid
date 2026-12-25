import type { ApiAttempt, ApiEvent, EventCreateInput, EventCreateResponse, EventPageResponse, HealthResponse } from "@/lib/types";

/** Typed boundary for the endpoints currently implemented by RelayGrid's FastAPI service. */
const apiBaseUrl = process.env.NEXT_PUBLIC_RELAYGRID_API_URL ?? "http://localhost:8001";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${apiBaseUrl}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (!response.ok) throw new Error(`RelayGrid API returned ${response.status}`);
  return response.json() as Promise<T>;
}

export function checkHealth(): Promise<HealthResponse> {
  return request<HealthResponse>("/health");
}

export function createEvent(input: EventCreateInput): Promise<EventCreateResponse> {
  return request<EventCreateResponse>("/v1/events", { method: "POST", body: JSON.stringify(input) });
}

export function listEvents(options: { limit?: number; offset?: number; status?: string; eventType?: string } = {}): Promise<EventPageResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.status) params.set("status", options.status);
  if (options.eventType) params.set("event_type", options.eventType);
  const query = params.size ? `?${params.toString()}` : "";
  return request<EventPageResponse>(`/v1/events${query}`);
}

export function getEvent(id: string): Promise<ApiEvent> {
  return request<ApiEvent>(`/v1/events/${encodeURIComponent(id)}`);
}

export function replayEvent(id: string): Promise<ApiEvent> {
  return request<ApiEvent>(`/v1/events/${encodeURIComponent(id)}/replay`, { method: "POST" });
}

export function listAttempts(id: string): Promise<ApiAttempt[]> {
  return request<ApiAttempt[]>(`/v1/events/${encodeURIComponent(id)}/attempts`);
}
