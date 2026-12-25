export type EventStatus = "delivered" | "pending" | "processing" | "failed";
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

export interface HealthResponse {
  status: string;
  database: string;
}
