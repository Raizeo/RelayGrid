import type { ActivityPoint, Destination, MetricValue, RelayEvent } from "@/lib/types";

// These fixtures are intentionally labeled as prototype data in the interface.
export const demoEvents: RelayEvent[] = [
  { id: "evt_8f2a91c4", eventType: "payment.succeeded", status: "delivered", attempts: 1, createdAt: "2026-12-25T14:42:00Z", deliveredAt: "2026-12-25T14:42:01Z", source: "Payments API", destination: "Payments webhook", payload: { payment_id: "pay_29184", amount: 12900, currency: "USD", customer_id: "cus_7db31" } },
  { id: "evt_7d1b63e9", eventType: "order.created", status: "pending", attempts: 0, createdAt: "2026-12-25T14:40:00Z", source: "Orders API", destination: "Orders webhook", payload: { order_id: "ord_61048", total: 8420, currency: "USD", items: 3 } },
  { id: "evt_5c9e21a7", eventType: "invoice.generated", status: "delivered", attempts: 2, createdAt: "2026-12-25T14:37:00Z", deliveredAt: "2026-12-25T14:37:09Z", source: "Billing API", destination: "Billing webhook", payload: { invoice_id: "inv_00291", amount_due: 4200, customer_id: "cus_891c2" } },
  { id: "evt_3a4f82d1", eventType: "subscription.updated", status: "failed", attempts: 5, createdAt: "2026-12-25T14:34:00Z", source: "Subscriptions API", destination: "Subscriptions webhook", payload: { subscription_id: "sub_73011", plan: "growth", status: "active" }, lastError: "Connection timed out after 10 seconds" },
  { id: "evt_2b6d19f8", eventType: "user.registered", status: "delivered", attempts: 1, createdAt: "2026-12-25T14:30:00Z", deliveredAt: "2026-12-25T14:30:02Z", source: "Identity API", destination: "Identity webhook", payload: { user_id: "usr_92a1e", email: "alex@example.com", plan: "starter" } },
  { id: "evt_9d7c3b18", eventType: "cart.abandoned", status: "processing", attempts: 1, createdAt: "2026-12-25T14:28:00Z", source: "Commerce API", destination: "Orders webhook", payload: { cart_id: "cart_1142", items: 2, value: 5800 } },
  { id: "evt_4e83a2f0", eventType: "payment.refunded", status: "delivered", attempts: 1, createdAt: "2026-12-25T14:22:00Z", deliveredAt: "2026-12-25T14:22:03Z", source: "Payments API", destination: "Payments webhook", payload: { payment_id: "pay_16720", refund_id: "ref_3301", amount: 2400 } },
  { id: "evt_6f1093ad", eventType: "customer.updated", status: "pending", attempts: 3, createdAt: "2026-12-25T14:16:00Z", source: "CRM API", destination: "CRM sync", payload: { customer_id: "cus_3a941", changed_fields: ["email", "timezone"] }, lastError: "HTTP 503 from destination" },
];

export const demoDestinations: Destination[] = [
  { id: "dst_payments", name: "Payments webhook", url: "https://api.acme.dev/hooks/payments", events: ["payment.*", "invoice.*"], enabled: true, health: "healthy", lastDelivery: "2 min ago" },
  { id: "dst_orders", name: "Orders webhook", url: "https://api.acme.dev/hooks/orders", events: ["order.*", "cart.*"], enabled: true, health: "healthy", lastDelivery: "5 min ago" },
  { id: "dst_subscriptions", name: "Subscriptions webhook", url: "https://api.acme.dev/hooks/subscriptions", events: ["subscription.*"], enabled: true, health: "degraded", lastDelivery: "18 min ago" },
  { id: "dst_crm", name: "CRM sync", url: "https://hooks.crm-example.io/relaygrid", events: ["customer.*", "user.*"], enabled: false, health: "unverified", lastDelivery: "Never" },
];

export const overviewMetrics: MetricValue[] = [
  { label: "Events received", value: "12,482", detail: "+12.8% vs. last period", direction: "up" },
  { label: "Delivery success", value: "99.2%", detail: "+0.4% vs. last period", direction: "up" },
  { label: "In queue", value: "38", detail: "Oldest event · 42 sec", direction: "neutral" },
  { label: "Failed deliveries", value: "12", detail: "3 need attention", direction: "down" },
];

export const activity24h: ActivityPoint[] = [
  { label: "00:00", received: 31, delivered: 30 }, { label: "02:00", received: 22, delivered: 22 },
  { label: "04:00", received: 37, delivered: 35 }, { label: "06:00", received: 48, delivered: 47 },
  { label: "08:00", received: 76, delivered: 74 }, { label: "10:00", received: 59, delivered: 58 },
  { label: "12:00", received: 94, delivered: 92 }, { label: "14:00", received: 82, delivered: 80 },
  { label: "16:00", received: 111, delivered: 109 }, { label: "18:00", received: 91, delivered: 89 },
  { label: "20:00", received: 126, delivered: 123 }, { label: "22:00", received: 105, delivered: 103 },
];

export const activity7d: ActivityPoint[] = [
  { label: "Thu", received: 720, delivered: 711 }, { label: "Fri", received: 940, delivered: 928 },
  { label: "Sat", received: 680, delivered: 672 }, { label: "Sun", received: 810, delivered: 805 },
  { label: "Mon", received: 1180, delivered: 1165 }, { label: "Tue", received: 1320, delivered: 1307 },
  { label: "Wed", received: 1104, delivered: 1092 },
];

export const capabilities = [
  { name: "Event ingestion", endpoint: "POST /v1/events", state: "Implemented", tone: "green" },
  { name: "Service health", endpoint: "GET /health", state: "Implemented", tone: "green" },
  { name: "Event history & delivery status", endpoint: "Not exposed yet", state: "Prototype", tone: "violet" },
  { name: "Destination management", endpoint: "Not exposed yet", state: "Prototype", tone: "violet" },
  { name: "Analytics & workspace settings", endpoint: "Not exposed yet", state: "Prototype", tone: "violet" },
];
