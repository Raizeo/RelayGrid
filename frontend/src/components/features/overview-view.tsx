"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertCircle,
  ArrowRight,
  CheckCircle2,
  Clock3,
  Plus,
  RefreshCw,
  ShieldCheck,
  Zap,
} from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { ApiError, checkReady, getAnalyticsSummary, getSystemInfo, listEvents } from "@/lib/api";
import { formatDuration, formatPercent, formatRelative, shortId } from "@/lib/format";
import type { AnalyticsSummary, ApiEvent, SystemInfo, TimeRange } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import { EventDrawer } from "@/components/events/event-drawer";
import {
  EmptyState,
  ErrorBanner,
  MetricCard,
  PageHeader,
  Panel,
  StatusBadge,
  TableSkeleton,
} from "@/components/ui/primitives";

export function OverviewView() {
  const { setSendEventOpen, apiVersion, writesEnabled } = useApp();
  const writesDisabled = writesEnabled === false;
  const [range, setRange] = useState<TimeRange>("24h");
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null);
  const [recentEvents, setRecentEvents] = useState<ApiEvent[]>([]);
  const [systemInfo, setSystemInfo] = useState<SystemInfo | null>(null);
  const [readyState, setReadyState] = useState<"checking" | "ready" | "unavailable">("checking");
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [selected, setSelected] = useState<ApiEvent | null>(null);

  const requestKey = `${range}|${reload}|${apiVersion}`;
  const loading = loadedKey !== requestKey;

  useEffect(() => {
    const controller = new AbortController();

    Promise.all([
      getAnalyticsSummary(range, controller.signal),
      listEvents({ limit: 6, sort: "newest" }, controller.signal),
      getSystemInfo(controller.signal).catch(() => null),
      checkReady(controller.signal)
        .then(() => "ready" as const)
        .catch(() => "unavailable" as const),
    ])
      .then(([analytics, eventsPage, info, ready]) => {
        if (controller.signal.aborted) return;
        setSummary(analytics);
        setRecentEvents(eventsPage.items);
        setSystemInfo(info);
        setReadyState(ready);
        setError("");
      })
      .catch((err: unknown) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof ApiError ? err.detail : "Could not load overview metrics.");
        setReadyState("unavailable");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadedKey(requestKey);
      });

    return () => controller.abort();
  }, [range, reload, apiVersion, requestKey]);

  const queueDepth = summary
    ? summary.totals.pending + summary.totals.processing + summary.totals.retry_scheduled
    : 0;

  return (
    <>
      <PageHeader
        eyebrow="OPERATIONS"
        title="Overview"
        description="Live event ingestion, delivery health, and worker readiness."
        actions={
          <>
            <div className="segmented" role="group" aria-label="Time range">
              {(["24h", "7d", "30d"] as TimeRange[]).map((opt) => (
                <button
                  key={opt}
                  type="button"
                  className={range === opt ? "is-active" : ""}
                  onClick={() => setRange(opt)}
                >
                  {opt}
                </button>
              ))}
            </div>
            <button
              type="button"
              className="btn btn-secondary"
              disabled={loading}
              onClick={() => setReload((v) => v + 1)}
            >
              <RefreshCw size={14} className={loading ? "spin" : ""} /> Refresh
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={writesDisabled}
              title={
                writesDisabled
                  ? "Writes are disabled on this proxy (set RELAYGRID_PROXY_ALLOW_WRITES=true)."
                  : undefined
              }
              onClick={() => setSendEventOpen(true)}
            >
              <Plus size={14} /> Send event
            </button>
          </>
        }
      />

      {error && (
        <ErrorBanner
          title="Unable to reach RelayGrid API"
          detail={error}
          action={
            <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => setReload((v) => v + 1)}
              >
                <RefreshCw size={12} /> Retry
              </button>
              <Link href="/settings" className="btn btn-secondary btn-sm">
                Settings
              </Link>
            </div>
          }
        />
      )}

      <div className="metric-grid">
        <MetricCard
          loading={loading}
          label={`Events received (${range})`}
          value={summary ? summary.totals.received.toLocaleString() : "—"}
          sub={summary ? `${summary.totals.delivered.toLocaleString()} delivered · ${summary.totals.failed.toLocaleString()} failed` : "Awaiting API response"}
          icon={<Zap size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Delivery success rate"
          value={summary ? formatPercent(summary.delivery_rate) : "—"}
          sub={summary && summary.delivery_rate !== null ? "Across terminal events" : "No terminal events in range"}
          tone="success"
          icon={<CheckCircle2 size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Average delivery latency"
          value={summary ? formatDuration(summary.avg_latency_ms) : "—"}
          sub={summary && summary.p95_latency_ms !== null ? `p95 ${formatDuration(summary.p95_latency_ms)}` : "No completed attempts yet"}
          tone="warning"
          icon={<Clock3 size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Active queue depth"
          value={summary ? queueDepth.toLocaleString() : "—"}
          sub={
            summary
              ? `${summary.totals.pending} pending · ${summary.totals.retry_scheduled} retrying · ${summary.totals.processing} in flight`
              : "Awaiting API response"
          }
          tone={summary && summary.totals.failed > 0 ? "danger" : "accent"}
          icon={<Activity size={15} />}
        />
      </div>

      <div className="grid-overview">
        <Panel
          title="Delivery trend"
          description={`Persisted event volume and outcomes · last ${range}`}
          actions={
            <Link href="/analytics" className="btn btn-ghost">
              Full analytics <ArrowRight size={13} />
            </Link>
          }
        >
          <div className="chart-box">
            {summary && summary.series.length > 0 ? (
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={summary.series} margin={{ top: 10, right: 12, left: -18, bottom: 0 }}>
                  <defs>
                    <linearGradient id="ovReceived" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="var(--accent)" stopOpacity={0.28} />
                      <stop offset="100%" stopColor="var(--accent)" stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid stroke="var(--chart-grid)" strokeDasharray="3 4" vertical={false} />
                  <XAxis dataKey="label" tick={{ fill: "var(--chart-tick)", fontSize: 10.5 }} axisLine={false} tickLine={false} />
                  <YAxis allowDecimals={false} tick={{ fill: "var(--chart-tick)", fontSize: 10.5 }} axisLine={false} tickLine={false} />
                  <Tooltip
                    contentStyle={{
                      background: "var(--chart-tooltip-bg)",
                      border: "1px solid var(--border-strong)",
                      borderRadius: 8,
                      fontSize: 12,
                      color: "var(--text)",
                    }}
                  />
                  <Area type="monotone" dataKey="received" name="Received" stroke="var(--accent)" strokeWidth={2} fill="url(#ovReceived)" />
                  <Area type="monotone" dataKey="delivered" name="Delivered" stroke="var(--success)" strokeWidth={1.8} fillOpacity={0} />
                  <Area type="monotone" dataKey="failed" name="Failed" stroke="var(--danger)" strokeWidth={1.5} fillOpacity={0} />
                </AreaChart>
              </ResponsiveContainer>
            ) : (
              <EmptyState title="No trend data yet" detail="Send an event to see live ingestion and delivery series." />
            )}
          </div>
        </Panel>

        <Panel title="System readiness" description="Live probes & active delivery policy">
          <div className="panel-body">
            <div className="kv-list">
              <div className="kv-row">
                <span className="kv-key">
                  <ShieldCheck size={14} /> Database schema
                </span>
                <StatusBadge status={readyState === "ready" ? "ready" : readyState === "checking" ? "processing" : "unavailable"} />
              </div>
              <div className="kv-row">
                <span className="kv-key">API authentication</span>
                <StatusBadge status={systemInfo?.auth_enabled ? "enabled" : "planned"} />
              </div>
              <div className="kv-row">
                <span className="kv-key">Prometheus metrics</span>
                <StatusBadge status={systemInfo?.metrics_enabled ? "active" : "unavailable"} />
              </div>
              <div className="kv-row">
                <span className="kv-key">OpenTelemetry tracing</span>
                <StatusBadge status={systemInfo?.tracing_enabled ? "active" : "planned"} />
              </div>
              <div className="kv-row">
                <span className="kv-key">Active target origin</span>
                <span className="kv-val mono" style={{ fontSize: 11 }}>
                  {systemInfo?.delivery_target_origin ?? "—"}
                </span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Max delivery attempts</span>
                <span className="kv-val tabular">{systemInfo?.max_delivery_attempts ?? "—"}</span>
              </div>
            </div>
          </div>
        </Panel>
      </div>

      {summary && summary.recent_failures.length > 0 && (
        <Panel
          title="Recent failed events"
          description="Events that exhausted retries or hit permanent HTTP errors"
          className="panel"
          actions={
            <Link href="/events" className="btn btn-ghost">
              Inspect in Events <ArrowRight size={13} />
            </Link>
          }
        >
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Event type</th>
                  <th>Attempts</th>
                  <th>Last error</th>
                  <th>Created</th>
                </tr>
              </thead>
              <tbody>
                {summary.recent_failures.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <span className="cell-primary mono">{item.event_type}</span>
                      <span className="cell-sub mono">{shortId(item.id)}</span>
                    </td>
                    <td className="tabular">{item.attempts}</td>
                    <td style={{ maxWidth: 360, color: "var(--danger)", fontFamily: "var(--font-mono)", fontSize: 11.5 }}>
                      {item.last_error ?? "Unknown error"}
                    </td>
                    <td className="tabular">{formatRelative(item.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}

      <div style={{ marginTop: 18 }}>
        <Panel
          title="Recent events"
          description="Latest persisted events across the platform"
          actions={
            <Link href="/events" className="btn btn-ghost">
              Explore all <ArrowRight size={13} />
            </Link>
          }
        >
          {loading ? (
            <TableSkeleton rows={4} cols={5} />
          ) : recentEvents.length === 0 ? (
            <EmptyState
              icon={<AlertCircle size={18} />}
              title="No events recorded yet"
              detail="Submit your first webhook event to watch RelayGrid persist and deliver it."
              action={
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={writesDisabled}
                  title={
                    writesDisabled
                      ? "Writes are disabled on this proxy (set RELAYGRID_PROXY_ALLOW_WRITES=true)."
                      : undefined
                  }
                  onClick={() => setSendEventOpen(true)}
                >
                  <Plus size={13} /> Send test event
                </button>
              }
            />
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Event type</th>
                    <th>Event ID</th>
                    <th>Status</th>
                    <th>Attempts</th>
                    <th>Created</th>
                  </tr>
                </thead>
                <tbody>
                  {recentEvents.map((event) => (
                    <tr key={event.id} className="is-clickable" onClick={() => setSelected(event)}>
                      <td className="cell-primary mono">{event.event_type}</td>
                      <td className="mono">{shortId(event.id)}</td>
                      <td>
                        <StatusBadge status={event.status} />
                      </td>
                      <td className="tabular">{event.attempts}</td>
                      <td className="tabular">{formatRelative(event.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
      </div>

      {selected && (
        <EventDrawer
          event={selected}
          onClose={() => setSelected(null)}
          onReplayed={() => setReload((v) => v + 1)}
        />
      )}
    </>
  );
}
