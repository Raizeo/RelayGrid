"use client";

import { Fragment, useEffect, useState } from "react";
import Link from "next/link";
import { RefreshCw, ScrollText } from "lucide-react";
import { RelayGridApiError, isAbortError, listAuditLogs } from "@/lib/api";
import { formatRelative, formatUtc, shortId } from "@/lib/format";
import type { ApiAuditLog, AuditAction } from "@/lib/types";
import {
  CopyButton,
  EmptyState,
  ErrorBanner,
  PageHeader,
  Panel,
  TableSkeleton,
} from "@/components/ui/primitives";
import { useApp } from "@/components/providers/app-provider";

const PAGE_SIZE = 25;

type TimeWindow = "all" | "1h" | "24h" | "7d" | "30d";

const WINDOW_MS: Record<Exclude<TimeWindow, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "30d": 30 * 24 * 60 * 60 * 1000,
};

function metadataSummary(metadata: Record<string, string>): string {
  const entries = Object.entries(metadata);
  if (entries.length === 0) return "—";
  return entries
    .slice(0, 2)
    .map(([key, value]) => `${key}: ${shortId(value)}`)
    .join(" · ");
}

const ACTIONS: AuditAction[] = [
  "event.replayed",
  "destination.created",
  "destination.updated",
  "destination.deleted",
  "secret.rotated",
  "api_key.revoked",
];

export function AuditLogsView() {
  const { apiVersion } = useApp();
  const [actionFilter, setActionFilter] = useState<"all" | AuditAction>("all");
  const [resourceId, setResourceId] = useState("");
  const [timeWindow, setTimeWindow] = useState<TimeWindow>("all");
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState<ApiAuditLog[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<RelayGridApiError | null>(null);
  const [reload, setReload] = useState(0);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const occurredAfter =
      timeWindow === "all"
        ? undefined
        : new Date(Date.now() - WINDOW_MS[timeWindow]).toISOString();

    listAuditLogs(
      {
        limit: PAGE_SIZE,
        offset,
        action: actionFilter === "all" ? undefined : actionFilter,
        resourceId: resourceId.trim() || undefined,
        occurredAfter,
      },
      controller.signal,
    )
      .then((page) => {
        if (controller.signal.aborted) return;
        setItems(page.items);
        setTotal(page.total);
        setExpandedId(null);
        setError(null);
      })
      .catch((err: unknown) => {
        if (isAbortError(err, controller.signal)) return;
        setError(
          err instanceof RelayGridApiError
            ? err
            : new RelayGridApiError(0, "Could not load audit logs."),
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [actionFilter, resourceId, timeWindow, offset, reload, apiVersion]);

  const toggleExpanded = (id: string) => {
    setExpandedId((current) => (current === id ? null : id));
  };

  return (
    <>
      <PageHeader
        eyebrow="SECURITY"
        title="Audit Logs"
        description="Append-only record of sensitive actions — replays, destination changes, secret rotations, and API key revocations."
        actions={
          <button
            type="button"
            className="btn btn-secondary"
            disabled={loading}
            onClick={() => {
              setLoading(true);
              setReload((value) => value + 1);
            }}
          >
            <RefreshCw size={14} className={loading ? "spin" : ""} /> Refresh
          </button>
        }
      />

      <Panel
        title="Audit log entries"
        description={loading ? "Loading entries…" : `${total.toLocaleString()} entries`}
      >
        <div className="toolbar">
          <select
            className="select"
            aria-label="Filter audit logs by action"
            value={actionFilter}
            onChange={(event) => {
              setLoading(true);
              setActionFilter(event.target.value as "all" | AuditAction);
              setOffset(0);
            }}
          >
            <option value="all">All actions</option>
            {ACTIONS.map((value) => (
              <option key={value} value={value}>
                {value.replaceAll(".", " ")}
              </option>
            ))}
          </select>

          <input
            className="input"
            aria-label="Filter audit logs by resource ID"
            placeholder="Resource ID"
            value={resourceId}
            onChange={(event) => {
              setLoading(true);
              setResourceId(event.target.value);
              setOffset(0);
            }}
          />

          <select
            className="select"
            aria-label="Filter audit logs by time range"
            value={timeWindow}
            onChange={(event) => {
              setLoading(true);
              setTimeWindow(event.target.value as TimeWindow);
              setOffset(0);
            }}
          >
            <option value="all">All time</option>
            <option value="1h">Last hour</option>
            <option value="24h">Last 24 hours</option>
            <option value="7d">Last 7 days</option>
            <option value="30d">Last 30 days</option>
          </select>
          <span className="spacer" />
          <span style={{ fontSize: 12, color: "var(--muted)" }}>
            Click a row to inspect full metadata
          </span>
        </div>

        {error && (
          <div style={{ padding: 16 }}>
            <ErrorBanner
              detail={error.detail}
              code={error.code}
              requestId={error.requestId}
              details={error.details}
            />
          </div>
        )}

        {loading ? (
          <TableSkeleton rows={6} cols={4} />
        ) : error ? null : items.length === 0 ? (
          <EmptyState
            icon={<ScrollText size={18} />}
            title="No audit log entries found"
            detail="Entries appear here when events are replayed, destinations change, or secrets rotate. Try widening the filters."
          />
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Occurred</th>
                  <th>Action</th>
                  <th>Resource</th>
                  <th>Request ID</th>
                  <th>Metadata</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const expanded = expandedId === item.id;
                  return (
                    <Fragment key={item.id}>
                      <tr
                        key={item.id}
                        className="is-clickable"
                        tabIndex={0}
                        aria-expanded={expanded}
                        onClick={() => toggleExpanded(item.id)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            toggleExpanded(item.id);
                          }
                        }}
                      >
                        <td title={formatUtc(item.occurred_at)} className="tabular">
                          <span className="cell-primary">{formatRelative(item.occurred_at)}</span>
                          <span className="cell-sub">{formatUtc(item.occurred_at)}</span>
                        </td>
                        <td><span className="badge">{item.action}</span></td>
                        <td>
                          <span className="cell-primary">{item.resource_type}</span>
                          <span className="cell-sub mono">{shortId(item.resource_id)}</span>
                        </td>
                        <td className="mono">{item.request_id ? shortId(item.request_id) : "—"}</td>
                        <td className="mono">{metadataSummary(item.metadata)}</td>
                      </tr>
                      {expanded && (
                        <tr key={`${item.id}-details`}>
                          <td colSpan={5}>
                            <div style={{ display: "grid", gap: 12 }}>
                              <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
                                <span className="mono" style={{ fontSize: 12 }}>
                                  Resource: {item.resource_type} / {item.resource_id}
                                </span>
                                <CopyButton value={item.resource_id} label="Copy resource ID" />
                                {item.resource_type === "event" && (
                                  <Link
                                    className="btn btn-secondary btn-sm"
                                    href={`/events?q=${encodeURIComponent(item.resource_id)}`}
                                  >
                                    Open in Events
                                  </Link>
                                )}
                              </div>
                              {item.request_id && (
                                <CopyButton value={item.request_id} label="Copy request ID" />
                              )}
                              {item.actor_id && (
                                <span className="mono" style={{ fontSize: 12 }}>
                                  Actor: {item.actor_id}
                                </span>
                              )}
                              <div>
                                <pre
                                  className="mono"
                                  style={{
                                    margin: 0,
                                    padding: 12,
                                    borderRadius: 8,
                                    background: "var(--surface-muted, rgba(127,127,127,0.12))",
                                    overflowX: "auto",
                                    fontSize: 12,
                                  }}
                                >
                                  {JSON.stringify(item.metadata, null, 2)}
                                </pre>
                                <CopyButton
                                  value={JSON.stringify(item.metadata, null, 2)}
                                  label="Copy metadata JSON"
                                />
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        <div className="pagination">
          <span className="tabular">
            {total === 0
              ? "0 results"
              : `${offset + 1}–${Math.min(offset + PAGE_SIZE, total)} of ${total.toLocaleString()}`}
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={offset === 0 || loading}
              onClick={() => {
                setLoading(true);
                setOffset(Math.max(0, offset - PAGE_SIZE));
              }}
            >
              Previous
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={offset + PAGE_SIZE >= total || loading}
              onClick={() => {
                setLoading(true);
                setOffset(offset + PAGE_SIZE);
              }}
            >
              Next
            </button>
          </div>
        </div>
      </Panel>
    </>
  );
}
