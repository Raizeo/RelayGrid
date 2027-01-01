"use client";

import { useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import {
  Activity,
  BarChart3,
  LayoutDashboard,
  Moon,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Settings2,
  Sun,
  Webhook,
} from "lucide-react";
import { useApp } from "@/components/providers/app-provider";

interface CommandItem {
  id: string;
  label: string;
  hint: string;
  icon: React.ReactNode;
  run: () => void;
}

export function CommandPalette() {
  const router = useRouter();
  const {
    commandOpen,
    setCommandOpen,
    theme,
    toggleTheme,
    setSendEventOpen,
    refreshApiConnection,
    writesEnabled,
  } = useApp();
  const writesDisabled = writesEnabled === false;
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);

  const items = useMemo<CommandItem[]>(
    () => [
      { id: "nav-overview", label: "Go to Overview", hint: "Page", icon: <LayoutDashboard size={15} />, run: () => router.push("/") },
      { id: "nav-events", label: "Go to Events Explorer", hint: "Page", icon: <Radio size={15} />, run: () => router.push("/events") },
      { id: "nav-deliveries", label: "Go to Deliveries", hint: "Page", icon: <Activity size={15} />, run: () => router.push("/deliveries") },
      { id: "nav-destinations", label: "Go to Destinations", hint: "Page", icon: <Webhook size={15} />, run: () => router.push("/destinations") },
      { id: "nav-analytics", label: "Go to Analytics", hint: "Page", icon: <BarChart3 size={15} />, run: () => router.push("/analytics") },
      { id: "nav-settings", label: "Go to Settings", hint: "Page", icon: <Settings2 size={15} />, run: () => router.push("/settings") },
      {
        id: "act-send",
        label: "Send test webhook event",
        hint: writesDisabled ? "Writes off" : "Action",
        icon: <Plus size={15} />,
        run: () => {
          if (!writesDisabled) setSendEventOpen(true);
        },
      },
      { id: "act-theme", label: `Switch to ${theme === "dark" ? "light" : "dark"} mode`, hint: "Appearance", icon: theme === "dark" ? <Sun size={15} /> : <Moon size={15} />, run: () => toggleTheme() },
      { id: "act-ping", label: "Recheck API health", hint: "Action", icon: <RefreshCw size={15} />, run: () => refreshApiConnection() },
    ],
    [router, setSendEventOpen, theme, toggleTheme, refreshApiConnection, writesDisabled],
  );

  const filtered = useMemo(
    () =>
      items.filter((item) =>
        `${item.label} ${item.hint}`.toLowerCase().includes(query.trim().toLowerCase()),
      ),
    [items, query],
  );

  const close = () => {
    setQuery("");
    setSelected(0);
    setCommandOpen(false);
  };

  useEffect(() => {
    if (!commandOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setQuery("");
        setSelected(0);
        setCommandOpen(false);
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        setSelected((i) => Math.min(filtered.length - 1, i + 1));
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        setSelected((i) => Math.max(0, i - 1));
      } else if (event.key === "Enter" && filtered[selected]) {
        event.preventDefault();
        filtered[selected].run();
        setQuery("");
        setSelected(0);
        setCommandOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [commandOpen, filtered, selected, setCommandOpen]);

  if (!commandOpen) return null;

  return (
    <div className="backdrop" role="presentation" onClick={close}>
      <div
        className="cmd-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="cmd-input-row">
          <Search size={16} style={{ color: "var(--muted)" }} />
          <input
            autoFocus
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelected(0);
            }}
            placeholder="Jump to a page or run an action…"
            aria-label="Search commands"
          />
          <kbd style={{ fontSize: 10, padding: "2px 6px", border: "1px solid var(--border)", borderRadius: 4, color: "var(--muted)" }}>
            ESC
          </kbd>
        </div>
        <div className="cmd-list" role="listbox">
          {filtered.length === 0 ? (
            <div style={{ padding: 20, textAlign: "center", color: "var(--muted)", fontSize: 12.5 }}>
              No matching commands
            </div>
          ) : (
            filtered.map((item, idx) => (
              <button
                key={item.id}
                type="button"
                role="option"
                aria-selected={idx === selected}
                className={`cmd-item ${idx === selected ? "is-selected" : ""}`}
                onMouseEnter={() => setSelected(idx)}
                onClick={() => {
                  item.run();
                  setCommandOpen(false);
                }}
              >
                {item.icon}
                <span>{item.label}</span>
                <small>{item.hint}</small>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
