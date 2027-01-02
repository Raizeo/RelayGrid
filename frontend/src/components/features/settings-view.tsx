"use client";

import { useEffect, useState } from "react";
import { CheckCircle2, KeyRound, Moon, RefreshCw, ShieldAlert, Sun } from "lucide-react";
import {
  RelayGridApiError,
  checkHealth,
  checkReady,
  getApiBaseUrl,
  getSessionApiKey,
  getSystemInfo,
  isAbortError,
  setApiBaseUrl,
  setSessionApiKey,
} from "@/lib/api";
import { formatBytes } from "@/lib/format";
import type { SystemInfo } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import {
  ErrorBanner,
  InfoBanner,
  PageHeader,
  Panel,
  StatusBadge,
} from "@/components/ui/primitives";

export function SettingsView() {
  const { theme, setTheme, refreshApiConnection, notify, apiVersion } = useApp();
  const [baseUrlInput, setBaseUrlInput] = useState(() => getApiBaseUrl());
  const [apiKeyInput, setApiKeyInput] = useState(() => getSessionApiKey());
  const [probeState, setProbeState] = useState<"idle" | "checking" | "ok" | "error">("idle");
  const [probeMessage, setProbeMessage] = useState("");
  const [probeError, setProbeError] = useState<RelayGridApiError | null>(null);
  const [info, setInfo] = useState<SystemInfo | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getSystemInfo(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setInfo(data);
      })
      .catch((err: unknown) => {
        if (isAbortError(err, controller.signal)) return;
        setInfo(null);
      });
    return () => controller.abort();
  }, [apiVersion]);

  const handleSaveConnection = async (e: React.FormEvent) => {
    e.preventDefault();
    setApiBaseUrl(baseUrlInput);
    setSessionApiKey(apiKeyInput);
    setProbeState("checking");
    setProbeMessage("Testing /health and /ready…");
    setProbeError(null);
    try {
      const [health, ready] = await Promise.all([
        checkHealth(baseUrlInput),
        checkReady(baseUrlInput),
      ]);
      setProbeState("ok");
      setProbeMessage(`API ${health.status} · DB ${health.database} · schema ${ready.status}`);
      notify({ tone: "success", title: "Connection verified", description: `Connected to ${getApiBaseUrl()}` });
      refreshApiConnection();
    } catch (err) {
      setProbeState("error");
      setProbeMessage("");
      setProbeError(
        err instanceof RelayGridApiError
          ? err
          : new RelayGridApiError(0, "Could not reach RelayGrid API."),
      );
      notify({ tone: "error", title: "Connection failed", description: "Check URL, CORS origins, and server status." });
      refreshApiConnection();
    }
  };

  const handleClearKey = () => {
    setApiKeyInput("");
    setSessionApiKey("");
    notify({ tone: "info", title: "Session API key cleared" });
    refreshApiConnection();
  };

  return (
    <>
      <PageHeader
        eyebrow="CONFIGURATION"
        title="Settings"
        description="Browser connection settings, appearance, and live backend runtime policy."
      />

      <div className="grid-2">
        <Panel
          title="API connection"
          description="Target FastAPI instance and optional browser-session API key"
        >
          <form className="panel-body" onSubmit={handleSaveConnection}>
            <label className="form-field">
              <span>API base URL</span>
              <input
                className="input mono"
                type="url"
                required
                value={baseUrlInput}
                onChange={(e) => setBaseUrlInput(e.target.value)}
                placeholder="http://localhost:8001"
              />
            </label>

            <label className="form-field">
              <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <KeyRound size={13} /> Session X-API-Key (optional)
              </span>
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  className="input mono"
                  style={{ flex: 1 }}
                  type="password"
                  value={apiKeyInput}
                  onChange={(e) => setApiKeyInput(e.target.value)}
                  placeholder="Held in memory for this tab only"
                  autoComplete="off"
                />
                <button type="button" className="btn btn-secondary btn-sm" onClick={handleClearKey}>
                  Clear
                </button>
              </div>
            </label>

            <InfoBanner title="In-memory session scope" tone="warn">
              API keys entered here are held strictly in memory for this browser tab (never written to
              <code>localStorage</code> or <code>sessionStorage</code>). For production deployments, route
              requests through a server-side proxy (#40).
            </InfoBanner>

            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
              <button type="submit" className="btn btn-primary" disabled={probeState === "checking"}>
                {probeState === "checking" ? <RefreshCw size={14} className="spin" /> : <CheckCircle2 size={14} />}
                Save & test connection
              </button>
              {probeState === "ok" && <StatusBadge status="ready" />}
              {probeState === "error" && <StatusBadge status="unavailable" />}
            </div>
            {probeError && (
              <div style={{ marginTop: 12 }}>
                <ErrorBanner
                  title="Connection failed"
                  detail={probeError.detail}
                  code={probeError.code}
                  requestId={probeError.requestId}
                  details={probeError.details}
                />
              </div>
            )}
            {probeMessage && (
              <p
                role="status"
                className="mono"
                style={{
                  marginTop: 10,
                  marginBottom: 0,
                  fontSize: 11.5,
                  color: "var(--muted)",
                }}
              >
                {probeMessage}
              </p>
            )}
          </form>
        </Panel>

        <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          <Panel title="Appearance" description="Theme preference saved locally in this browser">
            <div className="panel-body">
              <div style={{ display: "flex", gap: 10 }}>
                <button
                  type="button"
                  className={`btn ${theme === "dark" ? "btn-primary" : "btn-secondary"}`}
                  onClick={() => setTheme("dark")}
                >
                  <Moon size={14} /> Dark (default)
                </button>
                <button
                  type="button"
                  className={`btn ${theme === "light" ? "btn-primary" : "btn-secondary"}`}
                  onClick={() => setTheme("light")}
                >
                  <Sun size={14} /> Light
                </button>
              </div>
            </div>
          </Panel>

          <Panel
            title="Live backend runtime policy"
            description="Read-only values reported by GET /v1/system/info (configured via environment variables)"
          >
            <div className="panel-body">
              {info ? (
                <div className="kv-list">
                  <div className="kv-row">
                    <span className="kv-key">Version</span>
                    <span className="kv-val mono">{info.version}</span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-key">API authentication</span>
                    <StatusBadge status={info.auth_enabled ? "enabled" : "planned"} />
                  </div>
                  <div className="kv-row">
                    <span className="kv-key">Max payload size</span>
                    <span className="kv-val tabular">{formatBytes(info.max_event_payload_bytes)}</span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-key">Worker concurrency / batch</span>
                    <span className="kv-val tabular">
                      {info.worker_concurrency} threads · batch {info.worker_batch_size}
                    </span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-key">Prometheus metrics</span>
                    <StatusBadge status={info.metrics_enabled ? "active" : "unavailable"} />
                  </div>
                  <div className="kv-row">
                    <span className="kv-key">OpenTelemetry tracing</span>
                    <StatusBadge status={info.tracing_enabled ? "active" : "planned"} />
                  </div>
                </div>
              ) : (
                <div style={{ display: "flex", alignItems: "center", gap: 8, color: "var(--muted)", fontSize: 12.5 }}>
                  <ShieldAlert size={15} />
                  Connect and authenticate to inspect live backend configuration.
                </div>
              )}
            </div>
          </Panel>
        </div>
      </div>
    </>
  );
}
