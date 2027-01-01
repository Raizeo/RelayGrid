"use client";

import { useEffect, useState } from "react";
import { RotateCcw, Send, X } from "lucide-react";
import { RelayGridApiError, createEvent } from "@/lib/api";
import { useApp } from "@/components/providers/app-provider";
import { ErrorBanner } from "@/components/ui/primitives";

const DEFAULT_PAYLOAD = `{
  "payment_id": "pay_demo_001",
  "amount": 1500,
  "currency": "USD"
}`;

export function SendEventModal() {
  const { sendEventOpen, setSendEventOpen, notify, refreshApiConnection } = useApp();
  const [eventType, setEventType] = useState("payment.succeeded");
  const [idempotencyKey, setIdempotencyKey] = useState("");
  const [payloadText, setPayloadText] = useState(DEFAULT_PAYLOAD);
  const [error, setError] = useState<RelayGridApiError | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!sendEventOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !submitting) {
        setError(null);
        setSendEventOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sendEventOpen, submitting, setSendEventOpen]);

  if (!sendEventOpen) return null;

  const close = () => {
    if (submitting) return;
    setError(null);
    setSendEventOpen(false);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    const trimmedType = eventType.trim();
    if (!trimmedType) {
      setError(new RelayGridApiError(0, "Event type is required."));
      return;
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(payloadText);
    } catch {
      setError(new RelayGridApiError(0, "Payload must be valid JSON."));
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setError(new RelayGridApiError(0, "Payload must be a JSON object."));
      return;
    }

    setSubmitting(true);
    try {
      const { event, duplicate } = await createEvent(
        { event_type: trimmedType, payload: parsed as Record<string, unknown> },
        { idempotencyKey: idempotencyKey || undefined },
      );
      notify({
        tone: "success",
        title: duplicate ? "Duplicate idempotent event returned" : "Event accepted for delivery",
        description: `${event.event_type} · ${event.id.slice(0, 8)}… (${event.status})`,
      });
      setIdempotencyKey("");
      setSendEventOpen(false);
      refreshApiConnection();
    } catch (err) {
      setError(
        err instanceof RelayGridApiError
          ? err
          : new RelayGridApiError(0, "Failed to submit event."),
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="backdrop" role="presentation" onClick={close}>
      <form
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="send-event-title"
        onSubmit={handleSubmit}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-head">
          <div>
            <div className="page-eyebrow">POST /V1/EVENTS</div>
            <h2 id="send-event-title">Send webhook event</h2>
          </div>
          <button
            type="button"
            className="icon-btn"
            aria-label="Close modal"
            disabled={submitting}
            onClick={close}
          >
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          <label className="form-field">
            <span>Event type</span>
            <input
              className="input mono"
              required
              maxLength={255}
              value={eventType}
              onChange={(e) => setEventType(e.target.value)}
              placeholder="payment.succeeded"
            />
          </label>

          <label className="form-field">
            <span>Idempotency-Key (optional)</span>
            <div style={{ display: "flex", gap: 6 }}>
              <input
                className="input mono"
                style={{ flex: 1 }}
                maxLength={255}
                value={idempotencyKey}
                onChange={(e) => setIdempotencyKey(e.target.value)}
                placeholder="e.g. demo-evt-001"
              />
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => setIdempotencyKey(`evt_${Date.now()}`)}
              >
                <RotateCcw size={12} /> Generate
              </button>
            </div>
          </label>

          <label className="form-field">
            <span>JSON payload</span>
            <textarea
              className="textarea"
              rows={8}
              value={payloadText}
              onChange={(e) => setPayloadText(e.target.value)}
              spellCheck={false}
            />
          </label>

          {error && (
            <ErrorBanner
              detail={error.detail}
              code={error.code}
              requestId={error.requestId}
              details={error.details}
            />
          )}
        </div>

        <div className="modal-foot">
          <button
            type="button"
            className="btn btn-secondary"
            disabled={submitting}
            onClick={close}
          >
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={submitting}>
            <Send size={13} />
            {submitting ? "Sending…" : "Send event"}
          </button>
        </div>
      </form>
    </div>
  );
}
