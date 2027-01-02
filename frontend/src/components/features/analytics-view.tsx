"use client";

import { useEffect, useState } from "react";
import { BarChart3, CheckCircle2, RefreshCw, Timer, Zap } from "lucide-react";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { RelayGridApiError, getAnalyticsSummary, isAbortError } from "@/lib/api";
import { formatDuration, formatPercent } from "@/lib/format";
import type { AnalyticsSummary, TimeRange } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import {
  EmptyState,
  ErrorBanner,
  MetricCard,
  PageHeader,
  Panel,
  TableSkeleton,
} from "@/components/ui/primitives";

export function AnalyticsView() {
  const { apiVersion } = useApp();
  const [range, setRange] = useState<TimeRange>("7d");
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<RelayGridApiError | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    getAnalyticsSummary(range, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setSummary(data);
        setError(null);
      })
      .catch((err: unknown) => {
        if (isAbortError(err, controller.signal)) return;
        setError(
          err instanceof RelayGridApiError
            ? err
            : new RelayGridApiError(0, "Could not load analytics summary."),
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [range, reload, apiVersion]);

  return (
    <>
      <PageHeader
        eyebrow="OBSERVABILITY"
        title="Analytics"
        description="Persisted throughput, delivery reliability, retry rates, and latency distributions."
        actions={
          <>
            <div className="segmented" role="group" aria-label="Analytics time range">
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
          </>
        }
      />

      {error && (
        <ErrorBanner
          detail={error.detail}
          code={error.code}
          requestId={error.requestId}
          details={error.details}
        />
      )}

      <div className="metric-grid">
        <MetricCard
          loading={loading}
          label="Events received"
          value={summary ? summary.totals.received.toLocaleString() : "—"}
          sub={`Window: last ${range}`}
          icon={<Zap size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Delivery success rate"
          value={summary ? formatPercent(summary.delivery_rate) : "—"}
          sub="Delivered / terminal events"
          tone="success"
          icon={<CheckCircle2 size={15} />}
        />
        <MetricCard
          loading={loading}
          label="p95 latency"
          value={summary ? formatDuration(summary.p95_latency_ms) : "—"}
          sub={summary ? `Average ${formatDuration(summary.avg_latency_ms)}` : "—"}
          tone="warning"
          icon={<Timer size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Retry rate"
          value={summary ? formatPercent(summary.retry_rate) : "—"}
          sub="Retried or interrupted / total attempts"
          tone={summary && (summary.retry_rate ?? 0) > 10 ? "danger" : "accent"}
          icon={<RefreshCw size={15} />}
        />
      </div>

      <div style={{ marginBottom: 18 }}>
        <Panel
          title="Event & delivery volume"
          description={`UTC buckets over the last ${range} from persisted PostgreSQL records`}
        >
          <div className="chart-box chart-box-lg">
            {loading ? (
              <div style={{ padding: 24 }}>
                <div className="skeleton" style={{ height: 220, width: "100%" }} />
              </div>
            ) : summary && summary.totals.received > 0 ? (
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={summary.series} margin={{ top: 14, right: 16, left: -14, bottom: 0 }}>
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
                  <Legend wrapperStyle={{ fontSize: 12, color: "var(--text-secondary)" }} />
                  <Line type="monotone" dataKey="received" name="Received" stroke="var(--accent)" strokeWidth={2.2} dot={false} />
                  <Line type="monotone" dataKey="delivered" name="Delivered" stroke="var(--success)" strokeWidth={2} dot={false} />
                  <Line type="monotone" dataKey="failed" name="Failed" stroke="var(--danger)" strokeWidth={1.8} dot={false} />
                </LineChart>
              </ResponsiveContainer>
            ) : (
              <EmptyState
                icon={<BarChart3 size={18} />}
                title={`No events in the last ${range}`}
                detail="Ingest webhook events to populate real throughput and delivery trend charts."
              />
            )}
          </div>
        </Panel>
      </div>

      <div className="grid-2">
        <Panel title="Latency distribution" description="Measured outbound HTTP delivery duration">
          <div className="panel-body">
            {summary && summary.latency_distribution.some((b) => b.count > 0) ? (
              summary.latency_distribution.map((bucket) => (
                <div className="bar-row" key={bucket.label}>
                  <span style={{ color: "var(--text-secondary)" }}>{bucket.label}</span>
                  <div className="bar-track">
                    <div className="bar-fill" style={{ width: `${bucket.percentage}%` }} />
                  </div>
                  <strong className="tabular" style={{ textAlign: "right" }}>
                    {bucket.count.toLocaleString()}
                  </strong>
                  <span className="tabular" style={{ textAlign: "right", color: "var(--muted)" }}>
                    {bucket.percentage}%
                  </span>
                </div>
              ))
            ) : (
              <EmptyState title="No completed attempts" detail="Latency buckets appear once deliveries finish." />
            )}
          </div>
        </Panel>

        <Panel title="Top event types" description="Highest volume event types in window">
          {loading ? (
            <TableSkeleton rows={4} cols={4} />
          ) : summary && summary.top_event_types.length > 0 ? (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Event type</th>
                    <th>Total</th>
                    <th>Delivered</th>
                    <th>Share</th>
                  </tr>
                </thead>
                <tbody>
                  {summary.top_event_types.map((row) => (
                    <tr key={row.event_type}>
                      <td className="cell-primary mono">{row.event_type}</td>
                      <td className="tabular">{row.count.toLocaleString()}</td>
                      <td className="tabular">{row.delivered.toLocaleString()}</td>
                      <td className="tabular">{row.share}%</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState title="No event types recorded" detail="Event breakdown populates automatically after ingestion." />
          )}
        </Panel>
      </div>
    </>
  );
}
