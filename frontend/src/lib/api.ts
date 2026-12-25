import type { EventCreateInput, EventCreateResponse, HealthResponse } from "@/lib/types";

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
