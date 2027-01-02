"use client";

import { useEffect, useState } from "react";
import { Plus, RefreshCw, Search, X } from "lucide-react";
import { ApiError, listEvents } from "@/lib/api";
import { formatRelative, formatUtc, shortId } from "@/lib/format";
import type { ApiEvent, EventSort } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import { EventDrawer } from "@/components/events/event-drawer";
import {
  EmptyState,
  ErrorBanner,
  PageHeader,
  Panel,
  StatusBadge,
  TableSkeleton,
} from "@/components/ui/primitives";

const PAGE_SIZE = 25;

export function EventsView() {
  const { setSendEventOpen, apiVersion, writesEnabled } = useApp();
  const writesDisabled = writesEnabled === false;
  const [searchInput, setSearchInput] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [status, setStatus] = useState("all");
  const [eventType, setEventType] = useState("");
  const [sort, setSort] = useState<EventSort>("newest");
  const [dateRange, setDateRange] = useState<"all" | "1h" | "24h" | "7d">("all");
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState<ApiEvent[]>([]);
  const [total, setTotal] = useState(0);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [selected, setSelected] = useState<ApiEvent | null>(null);

  const requestKey = `${offset}|${status}|${eventType}|${debouncedQuery}|${dateRange}|${sort}|${reload}|${apiVersion}`;
  const loading = loadedKey !== requestKey;

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput);
      setOffset(0);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  useEffect(() => {
    const controller = new AbortController();

    let createdAfter: string | undefined;
    if (dateRange === "1h") createdAfter = new Date(Date.now() - 3600_000).toISOString();
    if (dateRange === "24h") createdAfter = new Date(Date.now() - 86400_000).toISOString();
    if (dateRange === "7d") createdAfter = new Date(Date.now() - 7 * 86400_000).toISOString();

    listEvents(
      {
        limit: PAGE_SIZE,
        offset,
        status: status === "all" ? undefined : status,
        eventType: eventType.trim() || undefined,
        q: debouncedQuery.trim() || undefined,
        createdAfter,
        sort,
      },
      controller.signal,
    )
      .then((page) => {
        if (controller.signal.aborted) return;
        setItems(page.items);
        setTotal(page.total);
        setError("");
      })
      .catch((err: unknown) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof ApiError ? err.detail : "Could not load events.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadedKey(requestKey);
      });

    return () => controller.abort();
  }, [offset, status, eventType, debouncedQuery, dateRange, sort, reload, apiVersion, requestKey]);

  const hasFilters =
    searchInput.trim() !== "" ||
    status !== "all" ||
    eventType.trim() !== "" ||
    dateRange !== "all" ||
    sort !== "newest";

  const resetFilters = () => {
    setSearchInput("");
    setDebouncedQuery("");
    setStatus("all");
    setEventType("");
    setDateRange("all");
    setSort("newest");
    setOffset(0);
  };

  return (
    <>
      <PageHeader
        eyebrow="EVENT STREAM"
        title="Events"
        description="Search, filter, inspect JSON payloads, view attempt timelines, and replay events."
        actions={
          <>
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

      <Panel
        title="Event explorer"
        description={loading ? "Querying backend…" : `${total.toLocaleString()} matching events`}
        actions={
          hasFilters ? (
            <button type="button" className="btn btn-ghost" onClick={resetFilters}>
              <X size={13} /> Clear filters
            </button>
          ) : null
        }
      >
        <div className="toolbar">
          <div className="search-box">
            <Search size={14} />
            <input
              className="input"
              aria-label="Search events by type, ID, or request ID"
              placeholder="Search event type, ID, or request ID…"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
            />
          </div>

          <select
            className="select"
            aria-label="Filter by status"
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setOffset(0);
            }}
          >
            <option value="all">All statuses</option>
            <option value="delivered">Delivered</option>
            <option value="pending">Pending</option>
            <option value="processing">Processing</option>
            <option value="retry_scheduled">Retry scheduled</option>
            <option value="failed">Failed</option>
          </select>

          <select
            className="select"
            aria-label="Filter by time range"
            value={dateRange}
            onChange={(e) => {
              setDateRange(e.target.value as "all" | "1h" | "24h" | "7d");
              setOffset(0);
            }}
          >
            <option value="all">All time</option>
            <option value="1h">Last hour</option>
            <option value="24h">Last 24 hours</option>
            <option value="7d">Last 7 days</option>
          </select>

          <select
            className="select"
            aria-label="Sort events"
            value={sort}
            onChange={(e) => {
              setSort(e.target.value as EventSort);
              setOffset(0);
            }}
          >
            <option value="newest">Newest first</option>
            <option value="oldest">Oldest first</option>
            <option value="attempts_desc">Most attempts</option>
          </select>
        </div>

        {error && (
          <div style={{ padding: 16 }}>
            <ErrorBanner detail={error} />
          </div>
        )}

        {loading ? (
          <TableSkeleton rows={6} cols={5} />
        ) : !error && items.length === 0 ? (
          <EmptyState
            title={hasFilters ? "No events match your filters" : "No events yet"}
            detail={
              hasFilters
                ? "Try broadening your search query, status, or time range."
                : "Send a webhook event to start inspecting payloads and delivery status."
            }
            action={
              hasFilters ? (
                <button type="button" className="btn btn-secondary btn-sm" onClick={resetFilters}>
                  Reset filters
                </button>
              ) : (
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
                  <Plus size={13} /> Send event
                </button>
              )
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
                {items.map((event) => (
                  <tr key={event.id} className="is-clickable" onClick={() => setSelected(event)}>
                    <td>
                      <span className="cell-primary mono">{event.event_type}</span>
                      {event.request_id && <span className="cell-sub mono">req: {event.request_id}</span>}
                    </td>
                    <td className="mono">{shortId(event.id)}</td>
                    <td>
                      <StatusBadge status={event.status} />
                    </td>
                    <td className="tabular">{event.attempts}</td>
                    <td title={formatUtc(event.created_at)} className="tabular">
                      {formatRelative(event.created_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <div className="pagination">
          <span className="tabular">
            {total === 0 ? "0 results" : `${offset + 1}–${Math.min(offset + PAGE_SIZE, total)} of ${total.toLocaleString()}`}
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={offset === 0 || loading}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              Previous
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={offset + PAGE_SIZE >= total || loading}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              Next
            </button>
          </div>
        </div>
      </Panel>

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
