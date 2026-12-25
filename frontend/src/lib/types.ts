export type EventStatus = "delivered" | "pending" | "processing" | "retry_scheduled" | "failed";
export type DeliveryStatus = EventStatus;
export type DataMode = "backend" | "prototype";

export interface RelayEvent {
  id: string;
  eventType: string;
  status: EventStatus;
  attempts: number;
  createdAt: string;
  deliveredAt?: string;
  source: string;
  destination: string;
  payload: Record<string, unknown>;
  lastError?: string;
}

export interface Destination {
  id: string;
  name: string;
  url: string;
  events: string[];
  enabled: boolean;
  health: "healthy" | "degraded" | "unverified";
  lastDelivery: string;
}

export interface ActivityPoint {
  label: string;
  received: number;
  delivered: number;
}

export interface MetricValue {
  label: string;
  value: string;
  detail: string;
  direction?: "up" | "down" | "neutral";
}

export interface EventCreateInput {
  event_type: string;
  payload: Record<string, unknown>;
}

export interface EventCreateResponse {
  id: string;
  event_type: string;
  status: string;
}

export interface ApiEvent {
  id: string;
  event_type: string;
  payload: Record<string, unknown>;
  status: EventStatus;
  attempts: number;
  created_at: string;
  delivered_at?: string | null;
  next_attempt_at?: string | null;
  last_error?: string | null;
  request_id?: string | null;
}

export interface EventPageResponse {
  items: ApiEvent[];
  total: number;
  limit: number;
  offset: number;
}

export interface ApiAttempt {
  id: string;
  attempt_number: number;
  status: string;
  started_at: string;
  completed_at?: string | null;
  response_status?: number | null;
  error?: string | null;
  duration_ms?: number | null;
  next_retry_at?: string | null;
}

export interface HealthResponse {
  status: string;
  database: string;
}
