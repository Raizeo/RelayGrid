"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Activity, ArrowUpRight, Bell, ChartNoAxesCombined, ChevronDown, CircleHelp, Command, LayoutDashboard, Menu, Radio, Settings2, Webhook, X, Zap } from "lucide-react";
import type { ReactNode } from "react";

const navigation = [
  { group: "WORKSPACE", items: [
    { href: "/", label: "Overview", icon: LayoutDashboard },
    { href: "/events", label: "Events", icon: Radio, count: "24" },
    { href: "/deliveries", label: "Deliveries", icon: Activity },
    { href: "/destinations", label: "Destinations", icon: Webhook },
    { href: "/analytics", label: "Analytics", icon: ChartNoAxesCombined },
  ] },
  { group: "PREFERENCES", items: [{ href: "/settings", label: "Settings", icon: Settings2 }] },
];

const labels: Record<string, string> = { "/": "Overview", "/events": "Events", "/deliveries": "Deliveries", "/destinations": "Destinations", "/analytics": "Analytics", "/settings": "Settings" };

export default function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [mobileOpen, setMobileOpen] = useState(false);
  const [notice, setNotice] = useState("");
  const pageLabel = labels[pathname] ?? "Overview";
  return <div className="dashboard-shell">
    <button className="mobile-menu-button" aria-label={mobileOpen ? "Close navigation" : "Open navigation"} onClick={() => setMobileOpen(!mobileOpen)}>{mobileOpen ? <X size={20} /> : <Menu size={20} />}</button>
    {mobileOpen && <button className="sidebar-scrim" aria-label="Close navigation" onClick={() => setMobileOpen(false)} />}
    <aside className={`sidebar ${mobileOpen ? "sidebar-open" : ""}`}>
      <Link href="/" className="brand" onClick={() => setMobileOpen(false)}><span className="brand-mark"><Webhook size={19} /></span><span className="brand-name">relaygrid</span><span className="brand-version">DEV</span></Link>
      <button className="workspace-switcher" onClick={() => setNotice("Workspace switching will be available with multi-tenant accounts.")}><span className="workspace-avatar">A</span><span className="workspace-copy"><strong>Acme workspace</strong><small>Developer plan</small></span><ChevronDown size={15} /></button>
      <nav className="sidebar-navigation" aria-label="Main navigation">{navigation.map((section) => <div className="nav-group" key={section.group}><div className="nav-heading">{section.group}</div>{section.items.map(({ href, label, icon: Icon, count }) => <Link key={href} href={href} onClick={() => setMobileOpen(false)} className={`nav-item ${pathname === href ? "active" : ""}`} aria-current={pathname === href ? "page" : undefined}><Icon size={17} strokeWidth={1.8} /><span>{label}</span>{count && <span className="nav-count">{count}</span>}</Link>)}</div>)}</nav>
      <div className="sidebar-bottom"><div className="usage-card"><div className="usage-heading"><span>Monthly event volume</span><span>68%</span></div><div className="usage-track"><span /></div><small>6,820 of 10,000 events</small><div className="usage-footnote">Prototype estimate</div></div>
        <button className="nav-item sidebar-help" onClick={() => setNotice("Documentation links will be connected in a future release.")}><CircleHelp size={16} /><span>Documentation</span><ArrowUpRight size={13} className="nav-external" /></button>
        <div className="sidebar-user"><span className="user-avatar">V</span><span className="user-copy"><strong>Vera Chen</strong><small>vera@acme.dev</small></span><button className="icon-button user-menu" aria-label="Account menu" onClick={() => setNotice("Account controls are part of the prototype.")}><span>···</span></button></div>
      </div>
    </aside>
    <main className="main-content"><header className="topbar"><div className="breadcrumbs"><span>Acme workspace</span><span className="breadcrumb-slash">/</span><strong>{pageLabel}</strong></div><div className="topbar-actions"><span className="environment"><span className="environment-dot" />Development<ChevronDown size={13} /></span><span className="topbar-divider" /><button className="icon-button top-search" aria-label="Search events" onClick={() => router.push("/events")}><Command size={15} /><kbd>K</kbd></button><button className="icon-button notification-button" aria-label="Notifications" onClick={() => setNotice("You’re all caught up. Notifications are sample data.")}><Bell size={17} /><i /></button><button className="user-avatar top-avatar" aria-label="Profile" onClick={() => setNotice("Profile controls are part of the prototype.")}>V</button></div></header>
      <div className="page-content">{children}<footer className="page-footer"><span>RelayGrid Console <span className="footer-version">Prototype · v0.2</span></span><span>Built for reliable webhook delivery <span className="footer-dot">·</span><a href="https://github.com/Raizeo/RelayGrid" target="_blank" rel="noreferrer">GitHub <ArrowUpRight size={12} /></a></span></footer></div>
    </main>{notice && <div className="toast" role="status"><Zap size={15} />{notice}<button aria-label="Dismiss notification" onClick={() => setNotice("")}><X size={15} /></button></div>}
  </div>;
}
