import type { ReactNode } from "react";
import { Inbox, RefreshCw } from "lucide-react";
import { titleCase } from "./client";

export function Feedback({ error, message }: { error?: string; message?: string }) {
  return error ? <p className="ent-error" role="alert">{error}</p>
    : message ? <p className="ent-success" role="status">{message}</p> : null;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="ent-empty"><Inbox size={23} aria-hidden="true" /><p>{children}</p></div>;
}

export function Collection({ data, error, updated, refresh, empty, children }: {
  data: unknown[] | null;
  error: string;
  updated: Date | null;
  refresh: () => void;
  empty: string;
  children: ReactNode;
}) {
  return <>
    <div className="ent-data-status">
      <span>{updated ? "Last refreshed " + updated.toLocaleTimeString() : "Enterprise API"}</span>
      <button type="button" className="ent-icon" onClick={refresh} aria-label="Refresh records"><RefreshCw size={16} /></button>
    </div>
    <Feedback error={error && (data ? "Refresh failed. Showing previously fetched records. " : "") + error} />
    {data === null ? !error && <p className="ent-loading" role="status">Loading records…</p>
      : data.length === 0 ? <Empty>{empty}</Empty> : children}
  </>;
}

const tones: Record<string, string> = {
  ENABLED: "good", AVAILABLE: "good", ALLOW: "good", VERIFIED_SUCCESS: "good", ACTIVE: "good", APPROVED: "good", COMPLETED: "good", SUCCEEDED: "good",
  CRITICAL: "bad", HIGH: "bad", DISABLED: "bad", DENY: "bad", DENIED: "bad", FAILED: "bad", REJECTED: "bad", VERIFIED_FAILURE: "bad", REVOKED: "bad",
  REQUIRE_APPROVAL: "wait", REQUIRE_ADDITIONAL_VERIFICATION: "wait", DEFER: "wait",
  UNCERTAIN: "wait", PARTIAL_SUCCESS: "wait", CONFLICT: "wait", PENDING: "wait", PENDING_APPROVAL: "wait", AWAITING_APPROVAL: "wait",
};

export function Status({ value }: { value: string }) {
  return <span className={"ent-status " + (tones[value.toUpperCase()] ?? "neutral")}><i aria-hidden="true" />{titleCase(value)}</span>;
}

export function JsonBlock({ label, value }: { label: string; value: unknown }) {
  return <div className="ent-json"><h3>{label}</h3><pre tabIndex={0} aria-label={label}><code>{JSON.stringify(value, null, 2)}</code></pre></div>;
}

export function SearchRecords({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return <label className="ent-filter">{label}<input type="search" value={value} onChange={(event) => onChange(event.target.value)} /></label>;
}
