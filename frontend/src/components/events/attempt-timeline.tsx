"use client";

import { useMemo, useState } from "react";
import { formatDuration, formatRelative, formatUtc } from "@/lib/format";
import type { ApiAttempt, AttemptStatus } from "@/lib/types";
import { StatusBadge } from "@/components/ui/primitives";

const statuses: AttemptStatus[] = ["processing", "retry_scheduled", "interrupted", "failed", "delivered"];

export function orderAttempts(attempts: ApiAttempt[]): ApiAttempt[] {
  return [...attempts].sort((a, b) =>
    a.attempt_number - b.attempt_number || a.started_at.localeCompare(b.started_at) || a.id.localeCompare(b.id)
  );
}

export function AttemptTimeline({ attempts }: { attempts: ApiAttempt[] }) {
  const [filter, setFilter] = useState<AttemptStatus | "all">("all");
  const ordered = useMemo(() => orderAttempts(attempts), [attempts]);
  const visible = filter === "all" ? ordered : ordered.filter((attempt) => attempt.status === filter);

  if (ordered.length === 0) {
    return <p className="timeline-empty">No delivery attempts recorded yet. Waiting for a worker to claim this event.</p>;
  }

  return (
    <div>
      {ordered.length > 1 && (
        <div className="timeline-filters" role="group" aria-label="Filter attempts by status">
          {(["all", ...statuses.filter((status) => ordered.some((attempt) => attempt.status === status))] as const).map((status) => (
            <button
              type="button"
              key={status}
              className="timeline-filter"
              aria-pressed={filter === status}
              onClick={() => setFilter(status)}
            >
              {status === "all" ? "All" : status.replaceAll("_", " ")}
            </button>
          ))}
        </div>
      )}
      {visible.length === 0 ? (
        <p className="timeline-empty">No attempts match this status.</p>
      ) : (
        <ol className="timeline" aria-label="Delivery attempts">
          {visible.map((attempt) => {
            const tone = attempt.status.replaceAll("_", "-");
            return (
              <li className="timeline-item" key={attempt.id}>
                <div className={`timeline-node ${tone}`} aria-hidden="true">{attempt.attempt_number}</div>
                <div className="timeline-card">
                  <div className="timeline-card-top">
                    <span className="timeline-attempt-label">Attempt #{attempt.attempt_number}</span>
                    <StatusBadge status={attempt.status} />
                  </div>
                  <div className="timeline-meta mono">
                    {attempt.response_status == null ? "No HTTP response" : `HTTP ${attempt.response_status}`} · {formatDuration(attempt.duration_ms)}
                  </div>
                  <time className="timeline-meta tabular" dateTime={attempt.started_at} title={formatUtc(attempt.started_at)}>
                    Started {formatRelative(attempt.started_at)}
                  </time>
                  {attempt.completed_at && <div className="timeline-meta">Completed {formatUtc(attempt.completed_at)}</div>}
                  {attempt.error_code && <div className="timeline-meta">Failure code: <code>{attempt.error_code}</code></div>}
                  {attempt.error && <p className="timeline-error">{attempt.error}</p>}
                  {attempt.next_retry_at && (
                    <div className="timeline-meta" title={formatUtc(attempt.next_retry_at)}>
                      Next retry {formatRelative(attempt.next_retry_at)}
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
