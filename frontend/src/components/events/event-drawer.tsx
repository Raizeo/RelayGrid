"use client";

import { useEffect, useState } from "react";
import { RefreshCw, X } from "lucide-react";
import { ApiError, listAttempts, replayEvent } from "@/lib/api";
import { formatDuration, formatRelative, formatUtc } from "@/lib/format";
import type { ApiAttempt, ApiEvent } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CopyButton, ErrorBanner, StatusBadge } from "@/components/ui/primitives";

export function EventDrawer({
  event,
  onClose,
  onReplayed,
}: {
  event: ApiEvent;
  onClose: () => void;
  onReplayed?: (newEvent: ApiEvent) => void;
}) {
  const { notify, writesEnabled } = useApp();
  const writesDisabled = writesEnabled === false;
  const [attempts, setAttempts] = useState<ApiAttempt[]>([]);
  const [loadedEventId, setLoadedEventId] = useState<string | null>(null);
  const [attemptError, setAttemptError] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [replaying, setReplaying] = useState(false);
  const loadingAttempts = loadedEventId !== event.id;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !confirmOpen) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, confirmOpen]);

  useEffect(() => {
    const controller = new AbortController();
    listAttempts(event.id, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return;
        setAttempts(rows);
        setAttemptError("");
      })
      .catch((err: unknown) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setAttemptError(err instanceof ApiError ? err.detail : "Could not load delivery attempts.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadedEventId(event.id);
      });
    return () => controller.abort();
  }, [event.id]);

  const handleReplay = async () => {
    setReplaying(true);
    try {
      const created = await replayEvent(event.id);
      notify({
        tone: "success",
        title: "Event queued for replay",
        description: `Created new event ${created.id.slice(0, 8)}… (${created.status})`,
      });
      setConfirmOpen(false);
      onReplayed?.(created);
      onClose();
    } catch (err) {
      notify({
        tone: "error",
        title: "Replay failed",
        description: err instanceof ApiError ? err.detail : "Unable to replay event.",
      });
    } finally {
      setReplaying(false);
    }
  };

  const payloadPretty = JSON.stringify(event.payload, null, 2);

  return (
    <>
      <div className="backdrop align-right" role="presentation" onClick={onClose}>
        <section
          className="drawer"
          role="dialog"
          aria-modal="true"
          aria-label={`Event details for ${event.event_type}`}
          onClick={(e) => e.stopPropagation()}
        >
          <div className="drawer-head">
            <div style={{ minWidth: 0 }}>
              <div className="page-eyebrow">EVENT INSPECTOR</div>
              <h2 className="mono" style={{ wordBreak: "break-word" }}>
                {event.event_type}
              </h2>
            </div>
            <button type="button" className="icon-btn" aria-label="Close inspector" onClick={onClose}>
              <X size={17} />
            </button>
          </div>

          <div className="drawer-body">
            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8, marginBottom: 16 }}>
              <StatusBadge status={event.status} />
              <CopyButton value={event.id} label="Copy ID" />
              {event.request_id && <CopyButton value={event.request_id} label="Copy Request ID" />}
              <span className="spacer" />
              <button
                type="button"
                className="btn btn-primary btn-sm"
                disabled={writesDisabled}
                title={
                  writesDisabled
                    ? "Writes are disabled on this proxy (set RELAYGRID_PROXY_ALLOW_WRITES=true)."
                    : undefined
                }
                onClick={() => setConfirmOpen(true)}
              >
                <RefreshCw size={13} />
                Replay event
              </button>
            </div>
            {writesDisabled && (
              <p style={{ marginTop: -8, marginBottom: 14, fontSize: 11.5, color: "var(--muted)" }}>
                Replay is disabled while the proxy is in read-only mode (<code>RELAYGRID_PROXY_ALLOW_WRITES</code> is unset).
              </p>
            )}

            <div className="kv-list" style={{ marginBottom: 18 }}>
              <div className="kv-row">
                <span className="kv-key">Event ID</span>
                <span className="kv-val mono" style={{ fontSize: 11.5, wordBreak: "break-all" }}>
                  {event.id}
                </span>
              </div>
              {event.request_id && (
                <div className="kv-row">
                  <span className="kv-key">Request ID</span>
                  <span className="kv-val mono" style={{ fontSize: 11.5 }}>
                    {event.request_id}
                  </span>
                </div>
              )}
              <div className="kv-row">
                <span className="kv-key">Created</span>
                <span className="kv-val tabular">
                  {formatUtc(event.created_at)}{" "}
                  <span style={{ color: "var(--muted)", fontWeight: 400 }}>
                    ({formatRelative(event.created_at)})
                  </span>
                </span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Delivered</span>
                <span className="kv-val tabular">{formatUtc(event.delivered_at)}</span>
              </div>
              {event.next_attempt_at && (
                <div className="kv-row">
                  <span className="kv-key">Next retry</span>
                  <span className="kv-val tabular">
                    {formatUtc(event.next_attempt_at)} ({formatRelative(event.next_attempt_at)})
                  </span>
                </div>
              )}
              <div className="kv-row">
                <span className="kv-key">Attempts</span>
                <span className="kv-val tabular">{event.attempts}</span>
              </div>
            </div>

            {event.last_error && (
              <ErrorBanner title="Latest delivery error" detail={event.last_error} />
            )}

            <div style={{ marginBottom: 20 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
                <h3 style={{ margin: 0, fontSize: 13, fontWeight: 620 }}>Delivery attempt timeline</h3>
                <span style={{ fontSize: 11.5, color: "var(--muted)" }}>
                  {loadingAttempts ? "Loading…" : `${attempts.length} recorded`}
                </span>
              </div>
              {attemptError && <ErrorBanner detail={attemptError} />}
              {!loadingAttempts && !attemptError && attempts.length === 0 && (
                <p style={{ margin: 0, fontSize: 12.5, color: "var(--muted)" }}>
                  No delivery attempts recorded yet. Waiting for a worker to claim this event.
                </p>
              )}
              {!loadingAttempts && attempts.length > 0 && (
                <div className="timeline">
                  {attempts.map((attempt) => {
                    const tone = attempt.status.replaceAll("_", "-");
                    return (
                      <div className="timeline-item" key={attempt.id}>
                        <div className={`timeline-node ${tone}`}>{attempt.attempt_number}</div>
                        <div className="timeline-card">
                          <div className="timeline-card-top">
                            <StatusBadge status={attempt.status} />
                            <span className="mono timeline-meta">
                              {attempt.response_status ? `HTTP ${attempt.response_status}` : "No HTTP response"} ·{" "}
                              {formatDuration(attempt.duration_ms)}
                            </span>
                          </div>
                          <div className="timeline-meta tabular">{formatUtc(attempt.started_at)}</div>
                          {attempt.error && <p className="timeline-error">{attempt.error}</p>}
                          {attempt.next_retry_at && (
                            <div className="timeline-meta" style={{ marginTop: 4 }}>
                              Next retry scheduled: {formatUtc(attempt.next_retry_at)}
                            </div>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
                <h3 style={{ margin: 0, fontSize: 13, fontWeight: 620 }}>Payload</h3>
                <CopyButton value={payloadPretty} label="Copy JSON" />
              </div>
              <pre className="code-block">{payloadPretty}</pre>
            </div>
          </div>
        </section>
      </div>

      <ConfirmDialog
        open={confirmOpen}
        title="Replay this event?"
        description={`RelayGrid will create a new pending event with the same type ("${event.event_type}") and payload. Delivery is at-least-once and the original event record remains unchanged.`}
        confirmLabel="Confirm replay"
        busy={replaying}
        onConfirm={handleReplay}
        onCancel={() => setConfirmOpen(false)}
      />
    </>
  );
}
