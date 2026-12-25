import type { ReactNode } from "react";
import { ArrowDownRight, ArrowUpRight, Minus } from "lucide-react";
import type { MetricValue } from "@/lib/types";

export function PageHeader({ eyebrow, title, description, action }: { eyebrow: string; title: string; description: string; action?: ReactNode }) {
  return <div className="page-heading"><div><div className="eyebrow"><span className="eyebrow-mark" />{eyebrow}</div><h1>{title}</h1><p className="page-description">{description}</p></div>{action && <div className="heading-actions">{action}</div>}</div>;
}

export function Panel({ title, description, action, children, className = "" }: { title: string; description?: string; action?: ReactNode; children: ReactNode; className?: string }) {
  return <section className={`panel ${className}`}><div className="panel-heading"><div><h2>{title}</h2>{description && <p>{description}</p>}</div>{action}</div>{children}</section>;
}

export function MetricCard({ metric, icon }: { metric: MetricValue; icon: ReactNode }) {
  const trendIcon = metric.direction === "up" ? <ArrowUpRight size={14} /> : metric.direction === "down" ? <ArrowDownRight size={14} /> : <Minus size={14} />;
  return <article className="metric-card"><div className="metric-head"><span>{metric.label}</span><span className={`metric-icon ${metric.direction ?? "neutral"}`}>{icon}</span></div><strong>{metric.value}</strong><div className={`metric-detail ${metric.direction ?? "neutral"}`}>{trendIcon}{metric.detail}</div></article>;
}

export function StatusBadge({ status }: { status: string }) {
  const key = status.toLowerCase().replaceAll(" ", "-").replaceAll("_", "-");
  return <span className={`status-badge ${key}`}><span className="status-dot" />{status.replaceAll("_", " ")}</span>;
}

export function PrototypeNotice({ children = "Sample workspace data · actions are simulated" }: { children?: ReactNode }) {
  return <div className="prototype-notice"><span className="demo-mark">✳</span><span>{children}</span><span className="notice-tag">PROTOTYPE</span></div>;
}

export function DataTable({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`table-wrap ${className}`}><table className="data-table">{children}</table></div>;
}

export function EmptyState({ title, detail }: { title: string; detail: string }) {
  return <div className="empty-state"><span className="empty-state-icon">⌕</span><strong>{title}</strong><span>{detail}</span></div>;
}
