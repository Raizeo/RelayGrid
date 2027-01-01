"use client";

import { useEffect, useState } from "react";
import { CheckCircle2, Moon, RefreshCw, ShieldAlert, Sun } from "lucide-react";
import {
  ApiError,
  PROXY_BASE_PATH,
  checkHealth,
  checkReady,
  getSystemInfo,
} from "@/lib/api";
import { formatBytes } from "@/lib/format";
import type { SystemInfo } from "@/lib/types";
import { useApp } from "@/components/providers/app-provider";
import {
  InfoBanner,
  PageHeader,
  Panel,
  StatusBadge,
} from "@/components/ui/primitives";

export function SettingsView() {
  const { theme, setTheme, refreshApiConnection, notify, apiVersion, writesEnabled } = useApp();
  const [probeState, setProbeState] = useState<"idle" | "checking" | "ok" | "error">("idle");
  const [probeMessage, setProbeMessage] = useState("");
  const [info, setInfo] = useState<SystemInfo | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getSystemInfo(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setInfo(data);
      })
      .catch(() => {
        if (!controller.signal.aborted) setInfo(null);
      });
    return () => controller.abort();
  }, [apiVersion]);

  const handleTestConnection = async () => {
    setProbeState("checking");
    setProbeMessage("Testing /health and /ready via server-side proxy…");
    try {
      const [health, ready] = await Promise.all([checkHealth(), checkReady()]);
      setProbeState("ok");
      setProbeMessage(`API ${health.status} · DB ${health.database} · schema ${ready.status}`);
      notify({
        tone: "success",
        title: "Connection verified",
        description: `Proxy ${PROXY_BASE_PATH} reached the RelayGrid backend`,
      });
      refreshApiConnection();
    } catch (err) {
      setProbeState("error");
      setProbeMessage(err instanceof ApiError ? err.detail : "Could not reach RelayGrid API.");
      notify({
        tone: "error",
        title: "Connection failed",
        description: "Check RELAYGRID_API_URL, RELAYGRID_API_KEY, and backend status.",
      });
      refreshApiConnection();
    }
  };

  return (
    <>
      <PageHeader
        eyebrow="CONFIGURATION"
        title="Settings"
        description="Server-side proxy status, appearance, and live backend runtime policy."
      />

      <div className="grid-2">
        <Panel
          title="API connection"
          description="Requests are routed through the same-origin Next.js server-side proxy"
        >
          <div className="panel-body">
            <div className="kv-list" style={{ marginBottom: 14 }}>
              <div className="kv-row">
                <span className="kv-key">Proxy endpoint</span>
                <span className="kv-val mono">{PROXY_BASE_PATH}</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Browser credentials</span>
                <span className="badge info">none (server-injected)</span>
              </div>
              <div className="kv-row">
                <span className="kv-key">Proxy write access</span>
                <StatusBadge
                  status={
                    writesEnabled === null
                      ? "processing"
                      : writesEnabled
                        ? "enabled"
                        : "unavailable"
                  }
                />
              </div>
            </div>

            <InfoBanner title="Server-managed configuration" tone={writesEnabled === false ? "warn" : "info"}>
              The backend URL (<code>RELAYGRID_API_URL</code>) and API key (<code>RELAYGRID_API_KEY</code>) are
              configured exclusively on the server and never sent to the browser.
              {writesEnabled === false && (
                <>
                  {" "}
                  Event creation and replay are disabled until <code>RELAYGRID_PROXY_ALLOW_WRITES=true</code> is
                  set on the server.
                </>
              )}
            </InfoBanner>

            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
              <button
                type="button"
                className="btn btn-primary"
                disabled={probeState === "checking"}
                onClick={handleTestConnection}
              >
                {probeState === "checking" ? <RefreshCw size={14} className="spin" /> : <CheckCircle2 size={14} />}
                Test connection
              </button>
              {probeState === "ok" && <StatusBadge status="ready" />}
              {probeState === "error" && <StatusBadge status="unavailable" />}
            </div>
            {probeMessage && (
              <p
                role="status"
                className="mono"
                style={{
                  marginTop: 10,
                  marginBottom: 0,
                  fontSize: 11.5,
                  color: probeState === "error" ? "var(--danger)" : "var(--muted)",
                }}
              >
                {probeMessage}
              </p>
            )}
          </div>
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
                  Configure server proxy environment variables to inspect live backend configuration.
                </div>
              )}
            </div>
          </Panel>
        </div>
      </div>
    </>
  );
}
