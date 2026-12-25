"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { Activity, AlertCircle, ArrowRight, ArrowUpRight, Check, CheckCircle2, ChevronDown, CircleHelp, Clock3, Code2, Copy, Download, Filter, Globe2, MoreHorizontal, Plus, RefreshCw, Search, Send, ShieldCheck, SlidersHorizontal, Timer, Webhook, X, Zap } from "lucide-react";
import { Area, AreaChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { activity24h, activity7d, capabilities, demoDestinations, demoEvents, overviewMetrics } from "@/lib/mock-data";
import { listAttempts, listEvents, replayEvent } from "@/lib/api";
import type { ApiAttempt, Destination, EventStatus, RelayEvent } from "@/lib/types";
import { DataTable, EmptyState, MetricCard, PageHeader, Panel, PrototypeNotice, StatusBadge } from "@/components/ui";

const timeLabel = (value: string) => new Date(value).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "UTC" }) + " UTC";

function EventTable({ events, onSelect, compact = false }: { events: RelayEvent[]; onSelect?: (event: RelayEvent) => void; compact?: boolean }) {
  return <DataTable><thead><tr><th>EVENT</th><th>EVENT ID</th><th>STATUS</th><th>ATTEMPTS</th><th>TIME</th>{!compact && <th aria-label="Actions" />}</tr></thead><tbody>{events.map((event) => <tr key={event.id} className={onSelect ? "clickable-row" : ""} onClick={() => onSelect?.(event)}><td><div className="event-cell"><span className="event-glyph"><Zap size={14} /></span><span><strong>{event.eventType}</strong><small>{event.source}</small></span></div></td><td><code className="event-id">{event.id}</code></td><td><StatusBadge status={event.status} /></td><td className="attempt-cell">{event.attempts}{event.attempts > 1 && <span> attempts</span>}</td><td className="muted-cell">{timeLabel(event.createdAt)}</td>{!compact && <td><button className="row-action" aria-label={`View ${event.id}`} onClick={(e) => { e.stopPropagation(); onSelect?.(event); }}><MoreHorizontal size={17} /></button></td>}</tr>)}{events.length === 0 && <tr><td colSpan={compact ? 5 : 6}><EmptyState title="No events match" detail="Try adjusting your search or filters." /></td></tr>}</tbody></DataTable>;
}

function EventDetail({ event, onClose, live = false, onReplay }: { event: RelayEvent; onClose: () => void; live?: boolean; onReplay?: () => Promise<void> }) {
  const [copied, setCopied] = useState(false);
  const [replaying, setReplaying] = useState(false);
  const [replayError, setReplayError] = useState("");
  const [attempts, setAttempts] = useState<ApiAttempt[]>([]);
  const [attemptError, setAttemptError] = useState("");

  useEffect(() => {
    if (!live) return;
    let current = true;
    listAttempts(event.id)
      .then((result) => { if (current) setAttempts(result); })
      .catch((error: unknown) => { if (current) setAttemptError(error instanceof Error ? error.message : "Could not load attempts."); });
    return () => { current = false; };
  }, [event.id, live]);

  return <div className="modal-backdrop" role="presentation" onClick={onClose}>
    <section className="detail-drawer" role="dialog" aria-modal="true" aria-label="Event details" onClick={(e) => e.stopPropagation()}>
      <div className="drawer-header"><div><span className="drawer-eyebrow">EVENT INSPECTOR</span><h2>{event.eventType}</h2></div><button className="icon-button" aria-label="Close details" onClick={onClose}><X size={18} /></button></div>
      <div className="drawer-body">
        <div className="detail-summary"><StatusBadge status={event.status} /><code>{event.id}</code>{onReplay && <button className="small-button" disabled={replaying} onClick={async () => { setReplaying(true); setReplayError(""); try { await onReplay(); } catch (error) { setReplayError(error instanceof Error ? error.message : "Could not replay event."); } finally { setReplaying(false); } }}>{replaying ? "Replaying…" : "Replay event"}</button>}</div>
        {replayError && <div className="error-callout" role="alert"><AlertCircle size={15} /><span><strong>Replay failed</strong>{replayError}</span></div>}
        <div className="detail-grid"><div><small>Created</small><strong>{timeLabel(event.createdAt)}</strong></div><div><small>Attempts</small><strong>{event.attempts}</strong></div><div><small>Source</small><strong>{event.source}</strong></div><div><small>Destination</small><strong>{event.destination}</strong></div></div>
        {event.lastError && <div className="error-callout"><AlertCircle size={15} /><span><strong>Latest delivery error</strong>{event.lastError}</span></div>}
        {live && <section className="attempt-history"><h3>Delivery attempt history</h3>{attemptError && <div className="error-callout" role="alert">{attemptError}</div>}{attempts.length === 0 && !attemptError && <p>No delivery attempts have been recorded.</p>}{attempts.map((attempt) => <article className="attempt-row" key={attempt.id}><div><strong>Attempt {attempt.attempt_number}</strong><StatusBadge status={attempt.status} /></div><small>{timeLabel(attempt.started_at)} · {attempt.response_status ? `HTTP ${attempt.response_status}` : "No response"}{attempt.duration_ms == null ? "" : ` · ${attempt.duration_ms} ms`}</small>{attempt.error && <p>{attempt.error}</p>}{attempt.next_retry_at && <small>Retry scheduled for {timeLabel(attempt.next_retry_at)}</small>}</article>)}</section>}
        <div className="payload-heading"><div><h3>Payload</h3><span>application/json</span></div><button className="small-button" onClick={() => { navigator.clipboard?.writeText(JSON.stringify(event.payload, null, 2)); setCopied(true); }}>{copied ? <Check size={13} /> : <Copy size={13} />}{copied ? "Copied" : "Copy JSON"}</button></div>
        <pre className="payload-code">{JSON.stringify(event.payload, null, 2)}</pre>
        {!live && <div className="prototype-inline"><CircleHelp size={14} /> Event inspection is showing sample data.</div>}
      </div>
    </section>
  </div>;
}

function ActivityChart({ range }: { range: string }) {
  const data = range === "7 days" ? activity7d : activity24h;
  return <div className="chart-area"><ResponsiveContainer width="100%" height="100%"><AreaChart data={data} margin={{ top: 8, right: 8, left: -21, bottom: 0 }}><defs><linearGradient id="receivedFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="#a99bff" stopOpacity={0.3} /><stop offset="95%" stopColor="#a99bff" stopOpacity={0} /></linearGradient></defs><CartesianGrid stroke="#252a34" strokeDasharray="3 5" vertical={false} /><XAxis dataKey="label" axisLine={false} tickLine={false} tick={{ fill: "#777f8d", fontSize: 10 }} dy={8} /><YAxis axisLine={false} tickLine={false} tick={{ fill: "#777f8d", fontSize: 10 }} /><Tooltip contentStyle={{ background: "#141a22", border: "1px solid #29333f", borderRadius: 8, color: "#f4f6f8", fontSize: 11 }} /><Area type="monotone" dataKey="received" name="Received" stroke="#a99bff" strokeWidth={2} fill="url(#receivedFill)" /><Line type="monotone" dataKey="delivered" name="Delivered" stroke="#51d1a0" strokeWidth={1.5} dot={false} /></AreaChart></ResponsiveContainer></div>;
}

export function OverviewPage() {
  const [range, setRange] = useState("24 hours");
  const [selected, setSelected] = useState<RelayEvent | null>(null);
  return <><PageHeader eyebrow="WORKSPACE OVERVIEW" title="Overview" description="Your event pipeline at a glance." action={<><Link className="button button-secondary" href="/analytics"><ChartNoAxesCombinedIcon /> Analytics</Link><Link className="button button-primary" href="/events"><Plus size={15} /> Explore events</Link></>} /><PrototypeNotice />
    <div className="metric-grid">{overviewMetrics.map((metric, index) => <MetricCard key={metric.label} metric={metric} icon={[<Zap key="e" />, <CheckCircle2 key="c" />, <Clock3 key="t" />, <AlertCircle key="f" />][index]} />)}</div>
    <div className="overview-grid"><Panel title="Event activity" description="Event traffic across your workspace" action={<select aria-label="Chart date range" className="select-control compact-select" value={range} onChange={(e) => setRange(e.target.value)}><option>24 hours</option><option>7 days</option></select>} className="activity-panel"><div className="chart-insight"><strong>{range === "24 hours" ? "1,284" : "6,754"}</strong><span className="positive"><ArrowUpRight size={13} /> 12.8%</span><small>events received</small></div><ActivityChart range={range} /><div className="chart-legend"><span><i className="legend-received" />Received</span><span><i className="legend-delivered" />Delivered</span><span className="legend-sample">Illustrative data</span></div></Panel>
      <Panel title="System health" description="Backend capability overview" action={<span className="health-pill"><span />Demo status</span>} className="health-panel"><div className="health-banner"><span className="health-shield"><ShieldCheck size={21} /></span><div><strong>Pipeline ready for integration</strong><small>Current backend capabilities are listed below.</small></div></div><div className="health-rows"><div><span><RadioIcon /> API receiver</span><StatusBadge status="Implemented" /></div><div><span><Activity size={14} /> Delivery worker</span><StatusBadge status="Implemented" /></div><div><span><Webhook size={14} /> Destination manager</span><StatusBadge status="Prototype" /></div><div><span><Globe2 size={14} /> Database health</span><StatusBadge status="Via API" /></div></div><div className="health-note">Status values shown here are not live checks.</div></Panel></div>
    <Panel title="Recent events" description="The latest activity in this sample workspace" action={<a className="text-link" href="/events">All events <ArrowRight size={14} /></a>} className="recent-panel"><EventTable events={demoEvents.slice(0, 5)} onSelect={setSelected} compact /></Panel>
    {selected && <EventDetail event={selected} onClose={() => setSelected(null)} />}</>;
}

function ChartNoAxesCombinedIcon() { return <Activity size={15} />; }
function RadioIcon() { return <Activity size={14} />; }

export function EventsPage() {
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("all");
  const [selected, setSelected] = useState<RelayEvent | null>(null);
  const [events, setEvents] = useState<RelayEvent[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [reload, setReload] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const pageSize = 50;
  useEffect(() => {
    let current = true;
    listEvents({ limit: pageSize, offset, status: status === "all" ? undefined : status })
      .then((page) => {
        if (!current) return;
        setEvents(page.items.map((event) => ({
        id: event.id,
        eventType: event.event_type,
        status: event.status,
        attempts: event.attempts,
        createdAt: event.created_at,
        deliveredAt: event.delivered_at ?? undefined,
        source: "API",
        destination: "Single configured target",
        payload: event.payload,
        lastError: event.last_error ?? undefined,
        })));
        setTotal(page.total);
        setError("");
      })
      .catch((requestError: unknown) => {
        if (current) setError(requestError instanceof Error ? requestError.message : "Could not load events.");
      })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [offset, reload, status]);
  const refresh = () => { setLoading(true); setReload((value) => value + 1); };
  const filtered = useMemo(() => events.filter((event) => `${event.eventType} ${event.id} ${event.source}`.toLowerCase().includes(search.toLowerCase())), [events, search]);
  return <><PageHeader eyebrow="EVENT STREAM" title="Events" description="Inspect incoming events, payloads, and processing status." action={<button className="button button-primary" onClick={refresh} disabled={loading}><RefreshCw size={15} /> {loading ? "Loading" : "Refresh"}</button>} /><Panel title="All events" description={`${total} events in RelayGrid`} action={<button className="button button-secondary" onClick={() => { setSearch(""); setStatus("all"); setOffset(0); }}><RefreshCw size={14} /> Reset filters</button>}><div className="table-toolbar"><label className="search-control"><Search size={15} /><input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search event type, ID, or source" /></label><label className="filter-control"><Filter size={14} /><select aria-label="Filter event status" value={status} onChange={(e) => { setStatus(e.target.value); setOffset(0); }}><option value="all">All statuses</option><option value="delivered">Delivered</option><option value="pending">Pending</option><option value="processing">Processing</option><option value="retry_scheduled">Retry scheduled</option><option value="failed">Failed</option></select><ChevronDown size={13} /></label><span className="toolbar-spacer" /><button className="small-button" disabled={offset === 0 || loading} onClick={() => setOffset(Math.max(0, offset - pageSize))}>Previous</button><span className="data-count">{total === 0 ? "0" : `${offset + 1}–${Math.min(offset + pageSize, total)}`} of {total}</span><button className="small-button" disabled={offset + pageSize >= total || loading} onClick={() => setOffset(offset + pageSize)}>Next</button></div>{error && <div className="error-callout" role="alert"><AlertCircle size={15} /><span><strong>Event request failed</strong>{error}</span></div>}{loading ? <div className="empty-state" role="status">Loading events…</div> : !error && <EventTable events={filtered} onSelect={setSelected} />}</Panel>{selected && <EventDetail event={selected} onClose={() => setSelected(null)} live onReplay={async () => { await replayEvent(selected.id); setSelected(null); refresh(); }} />}</>;
}

export function DeliveriesPage() {
  const [filter, setFilter] = useState("all");
  const [events, setEvents] = useState(demoEvents);
  const [notice, setNotice] = useState("");
  const filtered = events.filter((event) => filter === "all" || event.status === filter);
  const retry = (id: string) => { setEvents((current) => current.map((event) => event.id === id ? { ...event, status: "pending" as EventStatus } : event)); setNotice("Retry queued in this local prototype."); };
  return <><PageHeader eyebrow="DELIVERY PIPELINE" title="Deliveries" description="Track webhook attempts and investigate delivery issues." action={<button className="button button-secondary" onClick={() => setNotice("Delivery list refreshed from local sample data.")}><RefreshCw size={14} /> Refresh</button>} /><PrototypeNotice>Delivery history and retry controls are simulated</PrototypeNotice><div className="delivery-summary"><div className="delivery-stat"><span className="stat-icon green"><CheckCircle2 size={16} /></span><span><small>Delivered</small><strong>1,192</strong></span><em>99.2%</em></div><div className="delivery-stat"><span className="stat-icon amber"><Clock3 size={16} /></span><span><small>Queued</small><strong>38</strong></span><em>oldest 42 sec</em></div><div className="delivery-stat"><span className="stat-icon red"><AlertCircle size={16} /></span><span><small>Failed</small><strong>12</strong></span><em>3 need attention</em></div><div className="delivery-stat"><span className="stat-icon purple"><Timer size={16} /></span><span><small>Median latency</small><strong>184 ms</strong></span><em>last 24h</em></div></div><Panel title="Delivery attempts" description="Individual event processing records" action={<button className="button button-secondary" onClick={() => setNotice("Export is not connected to a backend yet.")}><Download size={14} /> Export</button>}><div className="table-toolbar"><span className="filter-control"><SlidersHorizontal size={14} /><select aria-label="Filter deliveries" value={filter} onChange={(e) => setFilter(e.target.value)}><option value="all">All deliveries</option><option value="delivered">Delivered</option><option value="pending">Queued</option><option value="processing">Processing</option><option value="failed">Failed</option></select><ChevronDown size={13} /></span><span className="toolbar-spacer" /><span className="data-count">Showing {filtered.length} sample records</span></div><DataTable><thead><tr><th>EVENT / DESTINATION</th><th>STATUS</th><th>ATTEMPTS</th><th>LAST RESPONSE</th><th>CREATED</th><th /></tr></thead><tbody>{filtered.map((event) => <tr key={event.id}><td><div className="event-cell"><span className="event-glyph"><Zap size={14} /></span><span><strong>{event.eventType}</strong><small>{event.destination}</small></span></div></td><td><StatusBadge status={event.status} /></td><td className="attempt-cell">{event.attempts} {event.attempts === 1 ? "attempt" : "attempts"}</td><td className="muted-cell">{event.lastError ?? (event.status === "delivered" ? "HTTP 200 · 142 ms" : "Waiting for next attempt")}</td><td className="muted-cell">{timeLabel(event.createdAt)}</td><td>{event.status === "failed" && <button className="text-button" onClick={() => retry(event.id)}><RefreshCw size={13} /> Retry</button>}</td></tr>)}</tbody></DataTable></Panel>{notice && <div className="inline-toast" role="status">{notice}<button aria-label="Dismiss" onClick={() => setNotice("")}><X size={14} /></button></div>}</>;
}

export function DestinationsPage() {
  const [destinations, setDestinations] = useState(demoDestinations);
  const [showForm, setShowForm] = useState(false);
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [notice, setNotice] = useState("");
  const toggle = (id: string) => setDestinations((current) => current.map((item) => item.id === id ? { ...item, enabled: !item.enabled } : item));
  const addDestination = (e: React.FormEvent<HTMLFormElement>) => { e.preventDefault(); setDestinations((current) => [...current, { id: `dst_${Date.now()}`, name, url, events: ["*"], enabled: true, health: "unverified", lastDelivery: "Never" }]); setName(""); setUrl(""); setShowForm(false); setNotice("Destination added to local prototype data."); };
  return <><PageHeader eyebrow="ENDPOINT CONFIGURATION" title="Destinations" description="Configure the endpoints that receive your webhook events." action={<button className="button button-primary" onClick={() => setShowForm(true)}><Plus size={15} /> Add destination</button>} /><PrototypeNotice>Destination management is not exposed by the current backend</PrototypeNotice><div className="destination-callout"><span className="callout-icon"><Webhook size={17} /></span><div><strong>Connect your endpoints</strong><p>Destination settings in this screen are saved only in the current browser session. Backend delivery currently uses one fixed test URL.</p></div><span className="notice-tag">SIMULATED</span></div><div className="destination-grid">{destinations.map((destination) => <DestinationCard key={destination.id} destination={destination} onToggle={() => toggle(destination.id)} onTest={() => setNotice(`Test delivery to ${destination.name} is simulated.`)} />)}<button className="add-destination-card" onClick={() => setShowForm(true)}><span><Plus size={18} /></span><strong>Add a destination</strong><small>Connect a webhook endpoint</small></button></div>{showForm && <div className="modal-backdrop" onClick={() => setShowForm(false)}><form className="form-modal" onSubmit={addDestination} onClick={(e) => e.stopPropagation()}><div className="modal-title-row"><div><span className="drawer-eyebrow">NEW ENDPOINT</span><h2>Add destination</h2></div><button type="button" className="icon-button" aria-label="Close" onClick={() => setShowForm(false)}><X size={18} /></button></div><label>Destination name<input required value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Orders webhook" /></label><label>Endpoint URL<input required type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://api.example.com/webhooks" /></label><div className="form-note"><CircleHelp size={14} /> This entry is local prototype state and will not receive events.</div><div className="form-actions"><button type="button" className="button button-secondary" onClick={() => setShowForm(false)}>Cancel</button><button className="button button-primary"><Plus size={14} /> Add destination</button></div></form></div>}{notice && <div className="inline-toast" role="status">{notice}<button aria-label="Dismiss" onClick={() => setNotice("")}><X size={14} /></button></div>}</>;
}

function DestinationCard({ destination, onToggle, onTest }: { destination: Destination; onToggle: () => void; onTest: () => void }) {
  return <article className="destination-card"><div className="destination-card-top"><span className="destination-icon"><Webhook size={17} /></span><button className={`switch ${destination.enabled ? "is-on" : ""}`} role="switch" aria-checked={destination.enabled} aria-label={`${destination.enabled ? "Disable" : "Enable"} ${destination.name}`} onClick={onToggle}><span /></button></div><div className="destination-title"><h2>{destination.name}</h2><StatusBadge status={destination.health} /></div><code className="destination-url">{destination.url}</code><div className="destination-events">{destination.events.map((event) => <span key={event}>{event}</span>)}</div><div className="destination-card-foot"><span>Last delivery <strong>{destination.lastDelivery}</strong></span><button className="text-button" onClick={onTest}><Send size={13} /> Send test</button></div></article>;
}

export function AnalyticsPage() {
  const [range, setRange] = useState("7 days");
  const data = range === "24 hours" ? activity24h : activity7d;
  return <><PageHeader eyebrow="OBSERVABILITY" title="Analytics" description="Understand event volume and delivery performance over time." action={<label className="date-select"><Clock3 size={14} /><select value={range} onChange={(e) => setRange(e.target.value)} aria-label="Analytics time range"><option>7 days</option><option>24 hours</option></select><ChevronDown size={13} /></label>} /><PrototypeNotice>Analytics are illustrative and are not backed by a metrics endpoint</PrototypeNotice><div className="metric-grid analytics-metrics"><MetricCard metric={{ label: "Events received", value: range === "7 days" ? "6,754" : "1,284", detail: "+12.8% compared to prior period", direction: "up" }} icon={<Zap />} /><MetricCard metric={{ label: "Delivery rate", value: "99.2%", detail: "+0.4% compared to prior period", direction: "up" }} icon={<CheckCircle2 />} /><MetricCard metric={{ label: "P95 latency", value: "612 ms", detail: "-8.1% compared to prior period", direction: "up" }} icon={<Timer />} /><MetricCard metric={{ label: "Retry rate", value: "2.4%", detail: "-0.3% compared to prior period", direction: "up" }} icon={<RefreshCw />} /></div><Panel title="Event volume" description={`Incoming and successfully delivered events · last ${range}`} action={<span className="chart-live-pill"><i /> Sample series</span>} className="analytics-chart-panel"><div className="analytics-chart"><ResponsiveContainer width="100%" height="100%"><LineChart data={data} margin={{ top: 14, right: 12, left: -15, bottom: 0 }}><CartesianGrid stroke="#252a34" strokeDasharray="3 5" vertical={false} /><XAxis dataKey="label" axisLine={false} tickLine={false} tick={{ fill: "#7e8794", fontSize: 11 }} dy={10} /><YAxis axisLine={false} tickLine={false} tick={{ fill: "#7e8794", fontSize: 11 }} /><Tooltip contentStyle={{ background: "#141a22", border: "1px solid #29333f", borderRadius: 8, color: "#f4f6f8", fontSize: 11 }} /><Legend verticalAlign="top" align="right" height={32} iconType="circle" wrapperStyle={{ fontSize: 11, color: "#a5adba" }} /><Line type="monotone" dataKey="received" name="Received" stroke="#a99bff" strokeWidth={2.5} dot={false} activeDot={{ r: 4 }} /><Line type="monotone" dataKey="delivered" name="Delivered" stroke="#4dd1a0" strokeWidth={2} dot={false} activeDot={{ r: 4 }} /></LineChart></ResponsiveContainer></div></Panel><div className="analytics-lower"><Panel title="Delivery performance" description="Estimated delivery latency distribution"><div className="latency-list">{[{ label: "Under 100 ms", value: 68, count: "4,590" }, { label: "100–500 ms", value: 24, count: "1,620" }, { label: "500 ms–2 sec", value: 6, count: "405" }, { label: "Over 2 sec", value: 2, count: "139" }].map((row) => <div className="latency-row" key={row.label}><span>{row.label}</span><span className="latency-track"><i style={{ width: `${row.value}%` }} /></span><strong>{row.count}</strong><small>{row.value}%</small></div>)}</div></Panel><Panel title="Top event types" description="By received volume"><div className="top-types">{[["payment.succeeded", "2,480", "37%"], ["order.created", "1,692", "25%"], ["invoice.generated", "1,204", "18%"], ["Other events", "1,378", "20%"]].map(([event, count, share], index) => <div className="type-row" key={event}><span className="type-rank">0{index + 1}</span><strong>{event}</strong><span>{count}</span><small>{share}</small></div>)}</div></Panel></div></>;
}

export function SettingsPage() {
  const [saved, setSaved] = useState(false);
  const [toggles, setToggles] = useState({ failed: true, retries: true, digest: false });
  const [health, setHealth] = useState("Not connected");
  const checkConnection = async () => { setHealth("Checking…"); try { const { checkHealth } = await import("@/lib/api"); const result = await checkHealth(); setHealth(`${result.status} · database ${result.database}`); } catch { setHealth("Could not connect · start FastAPI on port 8001 and allow browser CORS"); } };
  return <><PageHeader eyebrow="WORKSPACE CONFIGURATION" title="Settings" description="Manage workspace preferences and integration details." action={<button className="button button-primary" onClick={() => { setSaved(true); window.setTimeout(() => setSaved(false), 2800); }}>{saved ? <Check size={15} /> : <CheckCircle2 size={15} />}{saved ? "Saved locally" : "Save changes"}</button>} /><PrototypeNotice>Preferences are local to this prototype · account and team controls are not available</PrototypeNotice><div className="settings-layout"><div className="settings-main"><Panel title="Workspace" description="General information about your RelayGrid workspace"><div className="settings-form-grid"><label>Workspace name<input defaultValue="Acme workspace" /></label><label>Workspace slug<div className="input-prefix"><span>relaygrid.dev/</span><input defaultValue="acme" /></div></label><label className="full-field">Description<textarea defaultValue="Webhook infrastructure for Acme's services." rows={3} /></label></div><div className="settings-footnote">Changes in this form are only stored in your current browser session.</div></Panel><Panel title="Notifications" description="Choose what you want to hear about"><div className="settings-options">{[{ key: "failed" as const, title: "Failed delivery alerts", detail: "Get notified when an event exhausts its retry attempts." }, { key: "retries" as const, title: "Delivery retry updates", detail: "Receive an update when RelayGrid schedules a retry." }, { key: "digest" as const, title: "Weekly workspace digest", detail: "A summary of event volume and delivery performance." }].map((item) => <div className="setting-option" key={item.key}><div><strong>{item.title}</strong><small>{item.detail}</small></div><button className={`switch ${toggles[item.key] ? "is-on" : ""}`} role="switch" aria-checked={toggles[item.key]} aria-label={item.title} onClick={() => setToggles((current) => ({ ...current, [item.key]: !current[item.key] }))}><span /></button></div>)}</div></Panel><Panel title="API connection" description="Current FastAPI endpoints and connection status"><div className="api-connection"><span className="api-icon"><Code2 size={17} /></span><div><strong>Local RelayGrid API</strong><code>http://localhost:8001</code></div><button className="button button-secondary" onClick={checkConnection}><RefreshCw size={13} /> Check connection</button></div><div className="connection-status"><span className={health.startsWith("healthy") ? "connected" : ""} />{health}</div><div className="capability-list">{capabilities.map((capability) => <div className="capability-row" key={capability.name}><span><strong>{capability.name}</strong><code>{capability.endpoint}</code></span><span className={`capability-tag ${capability.tone}`}>{capability.state}</span></div>)}</div></Panel></div><aside className="settings-aside"><div className="settings-side-card"><span className="settings-side-icon"><ShieldCheck size={18} /></span><h3>Integration status</h3><p>RelayGrid can accept and persist events. Event browsing, destinations, metrics, and preferences use prototype data.</p><a href="https://github.com/Raizeo/RelayGrid" target="_blank" rel="noreferrer">View repository <ArrowRight size={13} /></a></div><div className="settings-side-card compact-side"><span className="settings-side-icon amber-side"><CircleHelp size={18} /></span><h3>Need help?</h3><p>Review the current API endpoints and project roadmap.</p><a href="https://github.com/Raizeo/RelayGrid#api" target="_blank" rel="noreferrer">API documentation <ArrowRight size={13} /></a></div></aside></div></>;
}
