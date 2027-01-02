export type EventStatus = "delivered" | "pending" | "processing" | "retry_scheduled" | "failed";
export type AttemptStatus = "processing" | "delivered" | "retry_scheduled" | "failed" | "interrupted";
export type DeliveryErrorCode =
  | "http_3xx_redirect"
  | "http_408_timeout"
  | "http_425_too_early"
  | "http_429_rate_limited"
  | "http_4xx_client"
  | "http_5xx_server"
  | "connect_timeout"
  | "read_timeout"
  | "connect_error"
  | "dns_error"
  | "tls_error"
  | "network_error"
  | "lease_expired"
  | "max_attempts_exhausted";
export type TimeRange = "24h" | "7d" | "30d";
export type EventSort = "newest" | "oldest" | "attempts_desc";
export type ThemeMode = "dark" | "light";

export interface EventCreateInput {
  event_type: string;
  payload: Record<string, unknown>;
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
  error_code?: DeliveryErrorCode | null;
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
  status: AttemptStatus;
  started_at: string;
  completed_at?: string | null;
  response_status?: number | null;
  error?: string | null;
  error_code?: DeliveryErrorCode | null;
  duration_ms?: number | null;
  next_retry_at?: string | null;
}

export interface ConsoleAttemptItem extends ApiAttempt {
  event_id: string;
  event_type: string;
  event_status: EventStatus;
  request_id?: string | null;
}

export interface ConsoleAttemptPageResponse {
  items: ConsoleAttemptItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface AnalyticsSummary {
  range: TimeRange;
  window_start: string;
  window_end: string;
  totals: {
    received: number;
    delivered: number;
    pending: number;
    processing: number;
    retry_scheduled: number;
    failed: number;
  };
  attempt_counts: {
    delivered: number;
    retry_scheduled: number;
    failed: number;
    interrupted: number;
    processing: number;
  };
  delivery_rate: number | null;
  retry_rate: number | null;
  avg_latency_ms: number | null;
  p95_latency_ms: number | null;
  series: Array<{
    label: string;
    received: number;
    delivered: number;
    failed: number;
  }>;
  latency_distribution: Array<{
    label: string;
    count: number;
    percentage: number;
  }>;
  top_event_types: Array<{
    event_type: string;
    count: number;
    delivered: number;
    failed: number;
    share: number;
  }>;
  recent_failures: Array<{
    id: string;
    event_type: string;
    attempts: number;
    last_error: string | null;
    created_at: string;
  }>;
}

export interface SystemInfo {
  version: string;
  auth_enabled: boolean;
  delivery_target_origin: string;
  max_delivery_attempts: number;
  delivery_timeout_seconds: number;
  processing_lease_seconds: number;
  worker_concurrency: number;
  worker_batch_size: number;
  retry_backoff_base_seconds: number;
  retry_backoff_max_seconds: number;
  max_event_payload_bytes: number;
  metrics_enabled: boolean;
  tracing_enabled: boolean;
  test_webhook_enabled: boolean;
}

export interface HealthResponse {
  status: string;
  database: string;
}

export interface ReadyResponse {
  status: string;
}

export interface ApiErrorDetail {
  loc: Array<string | number>;
  msg: string;
  type: string;
}

export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    request_id?: string;
    details?: ApiErrorDetail[];
  };
}

export type AuditAction =
  | "event.replayed"
  | "destination.created"
  | "destination.updated"
  | "destination.deleted"
  | "secret.rotated"
  | "api_key.revoked";

export interface ApiAuditLog {
  id: string;
  occurred_at: string;
  action: AuditAction;
  resource_type: string;
  resource_id: string;
  actor_id: string | null;
  request_id: string | null;
  metadata: Record<string, string>;
}

export interface AuditLogPageResponse {
  items: ApiAuditLog[];
  total: number;
  limit: number;
  offset: number;
}
