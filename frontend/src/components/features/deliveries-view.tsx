"use client";

import { useEffect, useState } from "react";
import { Activity, AlertCircle, CheckCircle2, Clock3, RefreshCw } from "lucide-react";
import { ApiError, getAnalyticsSummary, getEvent, listAllAttempts } from "@/lib/api";
import { formatDuration, formatRelative, formatUtc, shortId } from "@/lib/format";
import type { AnalyticsSummary, ApiEvent, AttemptStatus, ConsoleAttemptItem } from "@/lib/types";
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

const PAGE_SIZE = 25;

export function DeliveriesView() {
  const { apiVersion, notify } = useApp();
  const [statusFilter, setStatusFilter] = useState<"all" | AttemptStatus>("all");
  const [cursorStack, setCursorStack] = useState<(string | null)[]>([null]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [attempts, setAttempts] = useState<ConsoleAttemptItem[]>([]);
  const [total, setTotal] = useState(0);
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [selectedEvent, setSelectedEvent] = useState<ApiEvent | null>(null);
  const cursor = cursorStack[cursorStack.length - 1] ?? null;
  const pageIndex = cursorStack.length - 1;

  useEffect(() => {
    const controller = new AbortController();

    Promise.all([
      listAllAttempts(
        {
          limit: PAGE_SIZE,
          cursor: cursor ?? undefined,
          status: statusFilter === "all" ? undefined : statusFilter,
        },
        controller.signal,
      ),
      getAnalyticsSummary("24h", controller.signal),
    ])
      .then(([page, analytics]) => {
        if (controller.signal.aborted) return;
        setAttempts(page.items);
        setTotal(page.total);
        setHasMore(page.has_more);
        setNextCursor(page.next_cursor);
        setSummary(analytics);
        setError("");
      })
      .catch((err: unknown) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof ApiError ? err.detail : "Could not load delivery attempts.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [cursor, statusFilter, reload, apiVersion]);

  const openEvent = async (eventId: string) => {
    try {
      const event = await getEvent(eventId);
      setSelectedEvent(event);
    } catch (err) {
      notify({
        tone: "error",
        title: "Could not open event",
        description: err instanceof ApiError ? err.detail : "Event unavailable.",
      });
    }
  };

  return (
    <>
      <PageHeader
        eyebrow="DELIVERY LOG"
        title="Deliveries"
        description="Every persisted outbound webhook attempt, response status, latency, and retry schedule."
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

      <div className="metric-grid">
        <MetricCard
          loading={loading}
          label="Delivered attempts (24h)"
          value={summary ? summary.attempt_counts.delivered.toLocaleString() : "—"}
          sub="HTTP 2xx responses"
          tone="success"
          icon={<CheckCircle2 size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Retry scheduled (24h)"
          value={summary ? summary.attempt_counts.retry_scheduled.toLocaleString() : "—"}
          sub="Backoff queued"
          tone="warning"
          icon={<Clock3 size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Interrupted leases (24h)"
          value={summary ? summary.attempt_counts.interrupted.toLocaleString() : "—"}
          sub="Recovered after lease expiry"
          tone="warning"
          icon={<Activity size={15} />}
        />
        <MetricCard
          loading={loading}
          label="Failed attempts (24h)"
          value={summary ? summary.attempt_counts.failed.toLocaleString() : "—"}
          sub="Terminal errors"
          tone="danger"
          icon={<AlertCircle size={15} />}
        />
      </div>

      <Panel
        title="Delivery attempts"
        description={loading ? "Loading attempts…" : `${total.toLocaleString()} persisted attempts`}
      >
        <div className="toolbar">
          <select
            className="select"
            aria-label="Filter attempts by status"
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value as "all" | AttemptStatus);
              setCursorStack([null]);
            }}
          >
            <option value="all">All outcomes</option>
            <option value="delivered">Delivered</option>
            <option value="retry_scheduled">Retry scheduled</option>
            <option value="processing">Processing</option>
            <option value="interrupted">Interrupted</option>
            <option value="failed">Failed</option>
          </select>
          <span className="spacer" />
          <span style={{ fontSize: 12, color: "var(--muted)" }}>
            Click any row to inspect the parent event & replay
          </span>
        </div>

        {error && (
          <div style={{ padding: 16 }}>
            <ErrorBanner detail={error} />
          </div>
        )}

        {loading ? (
          <TableSkeleton rows={6} cols={6} />
        ) : !error && attempts.length === 0 ? (
          <EmptyState
            icon={<Activity size={18} />}
            title="No delivery attempts found"
            detail="Attempts appear here once the delivery worker claims and sends events."
          />
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Event</th>
                  <th>Attempt</th>
                  <th>Outcome</th>
                  <th>HTTP</th>
                  <th>Latency</th>
                  <th>Started</th>
                </tr>
              </thead>
              <tbody>
                {attempts.map((attempt) => (
                  <tr
                    key={attempt.id}
                    className="is-clickable"
                    onClick={() => openEvent(attempt.event_id)}
                  >
                    <td>
                      <span className="cell-primary mono">{attempt.event_type}</span>
                      <span className="cell-sub mono">{shortId(attempt.event_id)}</span>
                    </td>
                    <td className="tabular">#{attempt.attempt_number}</td>
                    <td>
                      <StatusBadge status={attempt.status} />
                    </td>
                    <td className="mono">{attempt.response_status ?? "—"}</td>
                    <td className="tabular">{formatDuration(attempt.duration_ms)}</td>
                    <td title={formatUtc(attempt.started_at)} className="tabular">
                      {formatRelative(attempt.started_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <div className="pagination">
          <span className="tabular">
            {total === 0 ? "0 results" : `${pageIndex * PAGE_SIZE + 1}–${Math.min(pageIndex * PAGE_SIZE + attempts.length, total)} of ${total.toLocaleString()}`}
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={cursorStack.length <= 1 || loading}
              onClick={() => setCursorStack((stack) => stack.slice(0, -1))}
            >
              Previous
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={!hasMore || loading}
              onClick={() => {
                if (nextCursor) setCursorStack((stack) => [...stack, nextCursor]);
              }}
            >
              Next
            </button>
          </div>
        </div>
      </Panel>

      {selectedEvent && (
        <EventDrawer
          event={selectedEvent}
          onClose={() => setSelectedEvent(null)}
          onReplayed={() => setReload((v) => v + 1)}
        />
      )}
    </>
  );
}
