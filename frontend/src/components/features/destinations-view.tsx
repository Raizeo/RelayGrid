"use client";

import { useEffect, useState } from "react";
import { ArrowUpRight, RefreshCw, ShieldAlert, Webhook } from "lucide-react";
import { ApiError, getAnalyticsSummary, getSystemInfo } from "@/lib/api";
import { formatDuration, formatPercent } from "@/lib/format";
import type { AnalyticsSummary, SystemInfo } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import {
  ErrorBanner,
  InfoBanner,
  PageHeader,
  Panel,
  StatusBadge,
} from "@/components/ui/primitives";

const ROADMAP_ITEMS = [
  {
    title: "Multi-destination CRUD & fan-out delivery",
    issue: "#13",
    url: "https://github.com/Raizeo/RelayGrid/issues/13",
    detail: "Register multiple webhook endpoints per workspace with independent delivery tracking.",
  },
  {
    title: "SSRF protection & DNS-rebinding-safe transport",
    issue: "#55",
    url: "https://github.com/Raizeo/RelayGrid/issues/55",
    detail: "Required prerequisite before allowing user-supplied outbound destination URLs.",
  },
  {
    title: "Configurable HMAC-SHA256 webhook signatures",
    issue: "#9",
    url: "https://github.com/Raizeo/RelayGrid/issues/9",
    detail: "Cryptographic signing headers so consumers can verify authenticity.",
  },
  {
    title: "Event-type subscription filtering",
    issue: "#62",
    url: "https://github.com/Raizeo/RelayGrid/issues/62",
    detail: "Route exact and prefix-wildcard event types (e.g. payment.*) to specific destinations.",
  },
];

export function DestinationsView() {
  const { apiVersion } = useApp();
  const [info, setInfo] = useState<SystemInfo | null>(null);
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const requestKey = `${reload}|${apiVersion}`;
  const loading = loadedKey !== requestKey;

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([
      getSystemInfo(controller.signal),
      getAnalyticsSummary("24h", controller.signal),
    ])
      .then(([systemInfo, analytics]) => {
        if (controller.signal.aborted) return;
        setInfo(systemInfo);
        setSummary(analytics);
        setError("");
      })
      .catch((err: unknown) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof ApiError ? err.detail : "Could not load active destination info.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadedKey(requestKey);
      });
    return () => controller.abort();
  }, [reload, apiVersion, requestKey]);

  const targetHealth =
    summary && summary.delivery_rate !== null
      ? summary.delivery_rate >= 95
        ? "healthy"
        : "degraded"
      : "planned";

  return (
    <>
      <PageHeader
        eyebrow="ROUTING & ENDPOINTS"
        title="Destinations"
        description="Active delivery target health and upcoming multi-destination capabilities."
        actions={
          <button
            type="button"
            className="btn btn-secondary"
            disabled={loading}
            onClick={() => setReload((v) => v + 1)}
          >
            <RefreshCw size={14} className={loading ? "spin" : ""} /> Refresh
          </button>
        }
      />

      <InfoBanner title="Single-target mode active">
        RelayGrid currently delivers all events to one configured worker target (
        <code className="mono">DELIVERY_URL</code>). Multi-destination CRUD is intentionally withheld from this UI
        until persistent endpoints (#13) and SSRF transport protection (#55) land on the backend.
      </InfoBanner>

      {error && <ErrorBanner detail={error} />}

      <div className="grid-2">
        <Panel
          title="Active configured target"
          description="Origin reported by /v1/system/info (path, query, and credentials stripped)"
          actions={<StatusBadge status={targetHealth} />}
        >
          <div className="panel-body">
            <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 16 }}>
              <div className="empty-icon" style={{ marginBottom: 0 }}>
                <Webhook size={18} />
              </div>
              <div style={{ minWidth: 0 }}>
                <strong style={{ display: "block", fontSize: 13.5 }}>Default worker target</strong>
                <code className="mono" style={{ fontSize: 12, color: "var(--accent-text)", wordBreak: "break-all" }}>
                  {loading ? "Loading…" : info?.delivery_target_origin ?? "Unavailable"}
                </code>
              </div>
            </div>

            <div className="kv-list">
              <div className="kv-row">
                <span className="kv-key">Success rate (24h)</span>
                <span className="kv-val tabular">{summary ? formatPercent(summary.delivery_rate) : "—"}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Average latency (24h)</span>
                <span className="kv-val tabular">{summary ? formatDuration(summary.avg_latency_ms) : "—"}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">p95 latency (24h)</span>
                <span className="kv-val tabular">{summary ? formatDuration(summary.p95_latency_ms) : "—"}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Events delivered (24h)</span>
                <span className="kv-val tabular">{summary ? summary.totals.delivered.toLocaleString() : "—"}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Events failed (24h)</span>
                <span className="kv-val tabular">{summary ? summary.totals.failed.toLocaleString() : "—"}</span>
              </div>
            </div>
          </div>
        </Panel>

        <Panel title="Delivery & retry policy" description="Enforced by the background worker">
          <div className="panel-body">
            <div className="kv-list">
              <div className="kv-row">
                <span className="kv-key">Max delivery attempts</span>
                <span className="kv-val tabular">{info?.max_delivery_attempts ?? "—"}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Request timeout</span>
                <span className="kv-val tabular">
                  {info ? `${info.delivery_timeout_seconds} s` : "—"}
                </span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Processing lease</span>
                <span className="kv-val tabular">
                  {info ? `${info.processing_lease_seconds} s` : "—"}
                </span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Retry backoff window</span>
                <span className="kv-val tabular">
                  {info ? `${info.retry_backoff_base_seconds}s → ${info.retry_backoff_max_seconds}s` : "—"}
                </span>
              </div>
              <div className="kv-row">
                <span className="kv-key">HTTP redirects</span>
                <span className="badge info">disabled (SSRF safe)</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Built-in test sink</span>
                <StatusBadge status={info?.test_webhook_enabled ? "enabled" : "unavailable"} />
              </div>
            </div>
          </div>
        </Panel>
      </div>

      <Panel
        title="Multi-destination roadmap"
        description="Tracked on GitHub — no simulated destination cards are shown here"
      >
        <div className="panel-body">
          <div className="kv-list">
            {ROADMAP_ITEMS.map((item) => (
              <div className="kv-row" key={item.issue}>
                <div style={{ minWidth: 0 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <ShieldAlert size={14} style={{ color: "var(--accent-text)", flexShrink: 0 }} />
                    <strong style={{ color: "var(--text)", fontSize: 13 }}>{item.title}</strong>
                    <span className="badge planned">{item.issue}</span>
                  </div>
                  <p style={{ margin: "3px 0 0 22px", fontSize: 12, color: "var(--muted)" }}>{item.detail}</p>
                </div>
                <a
                  href={item.url}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-secondary btn-sm"
                >
                  View issue <ArrowUpRight size={12} />
                </a>
              </div>
            ))}
          </div>
        </div>
      </Panel>
    </>
  );
}
