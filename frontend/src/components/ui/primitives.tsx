"use client";

import { useState, type ReactNode } from "react";
import { AlertCircle, Check, Copy, Info, Search } from "lucide-react";
import { copyToClipboard } from "@/lib/format";
import type { ApiErrorDetail } from "@/lib/types";

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
}: {
  eyebrow: string;
  title: string;
  description: string;
  actions?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div>
        <div className="page-eyebrow">{eyebrow}</div>
        <h1 className="page-title">{title}</h1>
        <p className="page-desc">{description}</p>
      </div>
      {actions && <div className="header-actions">{actions}</div>}
    </header>
  );
}

export function Panel({
  title,
  description,
  actions,
  children,
  className = "",
}: {
  title: string;
  description?: string;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`panel ${className}`}>
      <div className="panel-head">
        <div>
          <h2 className="panel-title">{title}</h2>
          {description && <p className="panel-desc">{description}</p>}
        </div>
        {actions}
      </div>
      {children}
    </section>
  );
}

export function MetricCard({
  label,
  value,
  sub,
  icon,
  tone = "accent",
  loading = false,
}: {
  label: string;
  value: string;
  sub: string;
  icon: ReactNode;
  tone?: "accent" | "success" | "warning" | "danger";
  loading?: boolean;
}) {
  return (
    <article className="metric-card">
      <div className="metric-top">
        <span>{label}</span>
        <span className={`metric-icon ${tone}`}>{icon}</span>
      </div>
      {loading ? (
        <>
          <div className="skeleton" style={{ height: 30, width: "55%", margin: "12px 0 8px" }} />
          <div className="skeleton" style={{ height: 14, width: "70%" }} />
        </>
      ) : (
        <>
          <strong className="metric-value">{value}</strong>
          <div className="metric-sub">{sub}</div>
        </>
      )}
    </article>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const slug = status.toLowerCase().replaceAll(" ", "-").replaceAll("_", "-");
  return <span className={`badge ${slug}`}>{status.replaceAll("_", " ")}</span>;
}

export function ErrorBanner({
  title = "Request failed",
  detail,
  code,
  requestId,
  details,
  action,
}: {
  title?: string;
  detail: string;
  code?: string;
  requestId?: string;
  details?: ApiErrorDetail[];
  action?: ReactNode;
}) {
  return (
    <div className="banner banner-error" role="alert">
      <AlertCircle size={16} style={{ flexShrink: 0, marginTop: 1 }} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <strong>{title}</strong>
        <span>{detail}</span>
        {details && details.length > 0 && (
          <ul className="banner-details">
            {details.map((item, index) => (
              <li key={`${item.type}-${item.loc.join(".")}-${index}`}>
                {item.loc.length > 0 && <code className="banner-detail-loc">{item.loc.join(".")}: </code>}
                <span>{item.msg}</span>
              </li>
            ))}
          </ul>
        )}
        {(code || requestId) && (
          <div className="banner-meta">
            {code && <code className="banner-code">{code}</code>}
            {requestId && (
              <span className="banner-request-id">
                <span>
                  Request ID: <code className="mono">{requestId}</code>
                </span>
                <CopyButton value={requestId} label="Copy" ariaLabel="Copy request ID" />
              </span>
            )}
          </div>
        )}
      </div>
      {action}
    </div>
  );
}

export function InfoBanner({
  title,
  children,
  tone = "info",
}: {
  title: string;
  children: ReactNode;
  tone?: "info" | "warn";
}) {
  return (
    <div className={`banner ${tone === "warn" ? "banner-warn" : "banner-info"}`} role="status">
      <Info size={16} style={{ flexShrink: 0, marginTop: 1 }} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <strong>{title}</strong>
        <span>{children}</span>
      </div>
    </div>
  );
}

export function EmptyState({
  title,
  detail,
  icon,
  action,
}: {
  title: string;
  detail: string;
  icon?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <div className="empty-icon">{icon ?? <Search size={18} />}</div>
      <strong>{title}</strong>
      <p>{detail}</p>
      {action && <div style={{ marginTop: 6 }}>{action}</div>}
    </div>
  );
}

export function TableSkeleton({ rows = 5, cols = 5 }: { rows?: number; cols?: number }) {
  return (
    <div style={{ padding: "14px 16px", display: "flex", flexDirection: "column", gap: 12 }} role="status" aria-label="Loading">
      {Array.from({ length: rows }).map((_, r) => (
        <div key={r} style={{ display: "grid", gridTemplateColumns: `repeat(${cols}, 1fr)`, gap: 14 }}>
          {Array.from({ length: cols }).map((__, c) => (
            <div key={c} className="skeleton" style={{ height: 18, width: c === 0 ? "85%" : "65%" }} />
          ))}
        </div>
      ))}
    </div>
  );
}

export function CopyButton({
  value,
  label = "Copy",
  ariaLabel,
}: {
  value: string;
  label?: string;
  ariaLabel?: string;
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const ok = await copyToClipboard(value);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <button
      type="button"
      className="btn btn-secondary btn-sm"
      onClick={handleCopy}
      aria-label={ariaLabel ?? label}
    >
      {copied ? <Check size={13} /> : <Copy size={13} />}
      <span aria-live="polite" aria-atomic="true">{copied ? "Copied" : label}</span>
    </button>
  );
}
