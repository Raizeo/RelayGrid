"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { Plus, RefreshCw, Search, X } from "lucide-react";
import { RelayGridApiError, isAbortError, listEvents } from "@/lib/api";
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
  const { setSendEventOpen, apiVersion } = useApp();
  const router = useRouter();
  const params = useSearchParams();
  const query = params.get("q") ?? "";
  const debouncedQuery = query.length <= 255 && !query.includes("\0") ? query : "";
  const rawStatus = params.get("status") ?? "";
  const status = ["delivered", "pending", "processing", "retry_scheduled", "failed"].includes(rawStatus)
    ? rawStatus : "all";
  const rawSort = params.get("sort");
  const sort: EventSort = rawSort === "oldest" || rawSort === "attempts_desc" ? rawSort : "newest";
  const range = params.get("range");
  const dateRange = range === "1h" || range === "24h" || range === "7d" ? range : "all";
  const rawOffset = params.get("offset") ?? "";
  const offset = /^[0-9]+$/.test(rawOffset) && Number(rawOffset) <= 2147483647 ? Number(rawOffset) : 0;
  const [draft, setDraft] = useState<string | null>(null);
  const [previousQuery, setPreviousQuery] = useState(debouncedQuery);
  if (previousQuery !== debouncedQuery) {
    setPreviousQuery(debouncedQuery);
    setDraft(null);
  }
  const searchInput = draft ?? debouncedQuery;

  const replaceFilters = useCallback((changes: Partial<Record<"q" | "status" | "range" | "sort" | "offset", string>>) => {
    const values = { q: debouncedQuery, status, range: dateRange, sort, offset: "0", ...changes };
    const next = new URLSearchParams();
    if (values.q) next.set("q", values.q);
    if (values.status !== "all") next.set("status", values.status);
    if (values.range !== "all") next.set("range", values.range);
    if (values.sort !== "newest") next.set("sort", values.sort);
    if (values.offset !== "0") next.set("offset", values.offset);
    router.replace(next.size ? `/events?${next}` : "/events", { scroll: false });
  }, [router, debouncedQuery, status, dateRange, sort]);

  const setOffset = (value: number) => replaceFilters({ offset: String(value) });
  const [items, setItems] = useState<ApiEvent[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<RelayGridApiError | null>(null);
  const [reload, setReload] = useState(0);
  const [selected, setSelected] = useState<ApiEvent | null>(null);

  useEffect(() => {
    if (draft === null || draft === debouncedQuery) return;
    const source = window.location.href;
    const timer = window.setTimeout(() => {
      if (window.location.href === source) replaceFilters({ q: draft });
    }, 250);
    function cancelSearch() {
      window.clearTimeout(timer);
      setDraft(null);
    }
    // Cancel before the App Router processes history navigation.
    window.addEventListener("popstate", cancelSearch, true);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("popstate", cancelSearch, true);
    };
  }, [draft, debouncedQuery, replaceFilters]);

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
        setError(null);
      })
      .catch((err: unknown) => {
        if (isAbortError(err, controller.signal)) return;
        setError(
          err instanceof RelayGridApiError
            ? err
            : new RelayGridApiError(0, "Could not load events."),
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [offset, status, debouncedQuery, dateRange, sort, reload, apiVersion]);

  const hasFilters =
    searchInput.trim() !== "" ||
    status !== "all" ||
    dateRange !== "all" ||
    sort !== "newest";

  const resetFilters = () => {
    setDraft(null);
    router.replace("/events", { scroll: false });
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
            <button type="button" className="btn btn-primary" onClick={() => setSendEventOpen(true)}>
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
              maxLength={255}
              onChange={(e) => setDraft(e.target.value)}
            />
          </div>

          <select
            className="select"
            aria-label="Filter by status"
            value={status}
            onChange={(e) => {
              replaceFilters({ status: e.target.value });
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
              replaceFilters({ range: e.target.value });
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
              replaceFilters({ sort: e.target.value });
            }}
          >
            <option value="newest">Newest first</option>
            <option value="oldest">Oldest first</option>
            <option value="attempts_desc">Most attempts</option>
          </select>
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
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setSendEventOpen(true)}>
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
