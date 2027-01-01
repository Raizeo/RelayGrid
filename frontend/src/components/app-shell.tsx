"use client";

import { useState, type ReactNode } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  ArrowUpRight,
  BarChart3,
  LayoutDashboard,
  Menu,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Radio,
  Search,
  Settings2,
  Sun,
  Webhook,
  X,
} from "lucide-react";
import { useApp } from "@/components/providers/app-provider";
import { CommandPalette } from "@/components/ui/command-palette";
import { ToastViewport } from "@/components/ui/toast-viewport";
import { SendEventModal } from "@/components/events/send-event-modal";

const NAV_GROUPS = [
  {
    label: "PLATFORM",
    items: [
      { href: "/", label: "Overview", icon: LayoutDashboard },
      { href: "/events", label: "Events", icon: Radio },
      { href: "/deliveries", label: "Deliveries", icon: Activity },
      { href: "/destinations", label: "Destinations", icon: Webhook },
      { href: "/analytics", label: "Analytics", icon: BarChart3 },
    ],
  },
  {
    label: "SYSTEM",
    items: [{ href: "/settings", label: "Settings", icon: Settings2 }],
  },
];

const PAGE_LABELS: Record<string, string> = {
  "/": "Overview",
  "/events": "Events",
  "/deliveries": "Deliveries",
  "/destinations": "Destinations",
  "/analytics": "Analytics",
  "/settings": "Settings",
};

export default function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [mobileOpen, setMobileOpen] = useState(false);
  const {
    theme,
    toggleTheme,
    sidebarCollapsed,
    toggleSidebarCollapsed,
    setCommandOpen,
    setSendEventOpen,
    apiStatus,
    writesEnabled,
  } = useApp();

  const writesDisabled = writesEnabled === false;

  const currentLabel = PAGE_LABELS[pathname] ?? "Overview";

  return (
    <div className="app-shell">
      {mobileOpen && (
        <button
          type="button"
          className="mobile-scrim"
          aria-label="Close navigation menu"
          onClick={() => setMobileOpen(false)}
        />
      )}

      <aside className={`sidebar ${sidebarCollapsed ? "is-collapsed" : ""} ${mobileOpen ? "is-open" : ""}`}>
        <div className="brand-row">
          <Link href="/" className="brand-link" onClick={() => setMobileOpen(false)}>
            <span className="brand-mark">
              <Webhook size={16} />
            </span>
            {!sidebarCollapsed && (
              <>
                <span className="brand-text">RelayGrid</span>
                <span className="brand-tag">v0.2</span>
              </>
            )}
          </Link>
          <button
            type="button"
            className="collapse-btn"
            aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
            onClick={toggleSidebarCollapsed}
          >
            {sidebarCollapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}
          </button>
        </div>

        <nav aria-label="Main navigation" style={{ width: "100%" }}>
          {NAV_GROUPS.map((group) => (
            <div className="nav-section" key={group.label}>
              {!sidebarCollapsed && <div className="nav-section-label">{group.label}</div>}
              {group.items.map(({ href, label, icon: Icon }) => {
                const active = href === "/" ? pathname === "/" : pathname.startsWith(href);
                return (
                  <Link
                    key={href}
                    href={href}
                    onClick={() => setMobileOpen(false)}
                    className={`nav-link ${active ? "is-active" : ""}`}
                    aria-current={active ? "page" : undefined}
                    title={sidebarCollapsed ? label : undefined}
                  >
                    <Icon size={16} strokeWidth={1.85} />
                    {!sidebarCollapsed && <span>{label}</span>}
                  </Link>
                );
              })}
            </div>
          ))}
        </nav>

        <div className="sidebar-footer">
          {!sidebarCollapsed && (
            <div className="live-card">
              <div className="live-card-head">
                <span
                  className={`status-dot ${
                    apiStatus === "healthy" ? "ok" : apiStatus === "offline" ? "err" : "warn pulse"
                  }`}
                />
                <span>
                  {apiStatus === "healthy"
                    ? "API Connected"
                    : apiStatus === "offline"
                      ? "API Unreachable"
                      : "Checking API…"}
                </span>
              </div>
              <p className="mono" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                /api/relaygrid
              </p>
            </div>
          )}
          <a
            href="https://github.com/Raizeo/RelayGrid#readme"
            target="_blank"
            rel="noreferrer"
            className="nav-link"
            title={sidebarCollapsed ? "Documentation" : undefined}
          >
            <ArrowUpRight size={15} />
            {!sidebarCollapsed && <span>Documentation</span>}
          </a>
        </div>
      </aside>

      <div className={`main-area ${sidebarCollapsed ? "is-collapsed" : ""}`}>
        <header className="topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="icon-btn mobile-menu-btn"
              aria-label={mobileOpen ? "Close navigation" : "Open navigation"}
              onClick={() => setMobileOpen((prev) => !prev)}
            >
              {mobileOpen ? <X size={18} /> : <Menu size={18} />}
            </button>
            <nav className="breadcrumbs" aria-label="Breadcrumb">
              <span>RelayGrid</span>
              <span aria-hidden="true">/</span>
              <strong>{currentLabel}</strong>
            </nav>
          </div>

          <div className="topbar-right">
            <Link href="/settings" className="status-pill" title="API connection settings">
              <span
                className={`status-dot ${
                  apiStatus === "healthy" ? "ok" : apiStatus === "offline" ? "err" : "warn pulse"
                }`}
              />
              <span>
                {apiStatus === "healthy"
                  ? "Healthy"
                  : apiStatus === "offline"
                    ? "Offline"
                    : "Connecting"}
              </span>
            </Link>

            <button
              type="button"
              className="cmd-trigger"
              onClick={() => setCommandOpen(true)}
              aria-label="Open command palette"
            >
              <Search size={13} />
              <span className="cmd-label">Search…</span>
              <kbd>⌘K</kbd>
            </button>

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
              <Plus size={14} />
              <span className="cmd-label">Send event</span>
            </button>

            <button
              type="button"
              className="icon-btn"
              aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
              onClick={toggleTheme}
            >
              {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
            </button>
          </div>
        </header>

        <main className="page-container">
          {children}
          <footer className="page-footer">
            <span>RelayGrid · Durable webhook delivery infrastructure</span>
            <a href="https://github.com/Raizeo/RelayGrid" target="_blank" rel="noreferrer">
              GitHub <ArrowUpRight size={12} />
            </a>
          </footer>
        </main>
      </div>

      <CommandPalette />
      <SendEventModal />
      <ToastViewport />
    </div>
  );
}
