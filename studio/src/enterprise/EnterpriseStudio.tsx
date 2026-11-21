import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Activity, BookOpen, CheckCheck, Command, Fingerprint, Gauge, GitBranch, ListChecks, LockKeyhole, ScanLine, Settings, LogOut, Moon, Search, Server, ShieldCheck, Sun, Workflow } from "lucide-react";
import { createClient, describeError, type Principal } from "./client";
import { ActionsView } from "./Actions";
import { AgentsView } from "./Agents";
import { PoliciesView } from "./Policies";
import { RuntimeView } from "./Runtime";
import { GatewayInventory, Investigations, Organization } from "./Security";
import { AuditView, Overview } from "./views";

const destinations = [
  { id: "overview", name: "Command center", summary: "Tenant activity and control status", icon: Gauge },
  { id: "agents", name: "Agent registry", summary: "Agent identities and capabilities", icon: GitBranch },
  { id: "policies", name: "Policy studio", summary: "Rules, versions and simulation", icon: ShieldCheck },
  { id: "gateway", name: "Gateway activity", summary: "Governed MCP requests", icon: Server },
  { id: "runtime", name: "Runtime", summary: "Durable jobs and attempts", icon: Workflow },
  { id: "approvals", name: "Approvals", summary: "Exact operation review", icon: ListChecks },
  { id: "actions", name: "Actions", summary: "Policy decisions and dispatch records", icon: Activity },
  { id: "verification", name: "Verification", summary: "Observed action outcomes", icon: CheckCheck },
  { id: "investigations", name: "Investigations", summary: "Security alerts tied to governed operations", icon: ScanLine },
  { id: "audit", name: "Audit ledger", summary: "Tenant events and integrity references", icon: Fingerprint },
  { id: "organization", name: "Organization", summary: "Membership, access and action usage", icon: Settings },
] as const;
type View = typeof destinations[number]["id"];

const mark = import.meta.env.BASE_URL + "syndra-mark.svg";
function currentView(): View {
  const key = window.location.hash.slice(1);
  return destinations.find((item) => item.id === key)?.id ?? "overview";
}

export function EnterpriseStudio() {
  const [session, setSession] = useState<{ token: string; principal: Principal } | null>(null);
  const [notice, setNotice] = useState("");
  const [theme, setTheme] = useState<"dark" | "light">(
    () => window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark",
  );
  const currentToken = useRef("");
  const expire = useCallback((token: string) => {
    if (currentToken.current !== token) return;
    currentToken.current = "";
    setSession(null);
    setNotice("This access token expired or was revoked. Enter a valid token to reconnect.");
  }, []);
  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);
  const themeControl = <button className="ent-icon" type="button" aria-label={theme === "dark" ? "Use light theme" : "Use dark theme"} onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>
    {theme === "dark" ? <Sun size={18} /> : <Moon size={18} />}
  </button>;
  if (!session) return <ConnectScreen notice={notice} themeControl={themeControl} onConnect={(token, principal) => {
    currentToken.current = token;
    setSession({ token, principal });
    setNotice("");
  }} />;
  return <Console session={session} expire={expire} themeControl={themeControl} onDisconnect={() => {
    currentToken.current = "";
    setSession(null);
    setNotice("");
  }} />;
}

function Brand() {
  return <span className="ent-brand"><img src={mark} alt="" width="35" height="35" /><span><strong>Syndra</strong><small>Enterprise Studio</small></span></span>;
}

function ConnectScreen({ notice, themeControl, onConnect }: {
  notice: string;
  themeControl: React.ReactNode;
  onConnect: (token: string, principal: Principal) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = input.current?.value.trim();
    if (!token) return;
    setError("");
    setBusy(true);
    try {
      const principal = await createClient(token).get<Principal>("/v1/me");
      if (typeof principal.id !== "string" || typeof principal.tenant_id !== "string" || typeof principal.role !== "string") {
        throw new Error("The enterprise service did not return a valid identity.");
      }
      if (input.current) input.current.value = "";
      onConnect(token, principal);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  }
  return <div className="ent-entry">
    <header><Brand />{themeControl}</header>
    <main className="ent-entry-grid">
      <div className="ent-entry-story">
        <p className="ent-caption"><ShieldCheck size={17} /> Governed agent operations</p>
        <h1>Enterprise<span> Studio</span></h1>
        <p>Review what agents requested, what policy allowed, and what the evidence confirms.</p>
        <div className="ent-topography" aria-hidden="true"><span /><span /><span /><span /><span /><div><Fingerprint size={64} strokeWidth={1} /></div></div>
      </div>
      <form className="ent-connect" onSubmit={(event) => void connect(event)}>
        <LockKeyhole size={25} className="ent-accent" aria-hidden="true" />
        <h2>Connect to your organization</h2>
        <p>Use a short-lived access token issued for this enterprise service. The browser holds the token for this tab session.</p>
        <label htmlFor="enterprise-token">Access token</label>
        <input id="enterprise-token" ref={input} type="password" required maxLength={8192} autoComplete="off" spellCheck={false} />
        <button className="ent-primary" type="submit" disabled={busy}>{busy ? "Connecting…" : "Connect"}</button>
        {(error || notice) && <p className="ent-error" role="alert">{error || notice}</p>}
      </form>
    </main>
  </div>;
}

function Console({ session, expire, themeControl, onDisconnect }: {
  session: { token: string; principal: Principal };
  expire: (token: string) => void;
  themeControl: React.ReactNode;
  onDisconnect: () => void;
}) {
  const { principal } = session;
  const client = useMemo(() => createClient(session.token, () => expire(session.token)), [session.token, expire]);
  const [view, setView] = useState(currentView);
  const [selectedAction, setSelectedAction] = useState("");
  const [query, setQuery] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const destination = destinations.find((entry) => entry.id === view)!;

  useEffect(() => {
    const navigate = () => setView(currentView());
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  useEffect(() => {
    const keyboard = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k") return;
      event.preventDefault();
      setQuery("");
      if (dialog.current && !dialog.current.open) dialog.current.showModal();
      searchInput.current?.focus();
    };
    window.addEventListener("keydown", keyboard);
    return () => window.removeEventListener("keydown", keyboard);
  }, []);

  function navigate(next: View, action = "") {
    setSelectedAction(action);
    setView(next);
    window.location.hash = next;
    if (dialog.current?.open) dialog.current.close();
    requestAnimationFrame(() => heading.current?.focus({ preventScroll: true }));
  }

  return <div className="ent-shell">
    <a href="#enterprise-main" className="ent-skip">Skip to workspace</a>
    <aside className="ent-sidebar">
      <a className="ent-home" href="#overview" onClick={(event) => { event.preventDefault(); navigate("overview"); }}><Brand /></a>
      <div className="ent-organization"><span>Organization</span><strong>{principal.tenant_id}</strong></div>
      <nav aria-label="Enterprise workspace">
        {destinations.map(({ id, name, icon: Icon }) => <a key={id} href={"#" + id} aria-current={view === id ? "page" : undefined}
          onClick={(event) => { event.preventDefault(); navigate(id); }}><Icon size={18} aria-hidden="true" />{name}</a>)}
      </nav>
      <div className="ent-session">
        <strong>{principal.id}</strong><span>{principal.role}</span>
      </div>
    </aside>
    <main className="ent-main" id="enterprise-main" tabIndex={-1}>
      <header className="ent-toolbar">
        <span className="ent-toolbar-path">Workspace <span aria-hidden="true">/</span> {destination.name}</span>
        <div className="ent-toolbar-actions">
          <button type="button" className="ent-search-trigger" onClick={() => { setQuery(""); dialog.current?.showModal(); searchInput.current?.focus(); }} aria-label="Search workspace views">
            <Search size={17} /><span>Find a view</span><kbd><Command size={12} /> K</kbd>
          </button>
          {themeControl}
          <button className="ent-icon" type="button" onClick={onDisconnect} aria-label="Sign out"><LogOut size={18} /></button>
        </div>
      </header>
      <div className="ent-workspace">
        <div className="ent-page-heading">
          <span className="ent-page-icon"><destination.icon size={23} aria-hidden="true" /></span>
          <div><h1 tabIndex={-1} ref={heading}>{destination.name}</h1><p>{destination.summary}</p></div>
          <a className="ent-api-link" href="/docs" target="_blank" rel="noreferrer"><BookOpen size={17} />API reference</a>
        </div>
        {view === "overview" && <Overview client={client} openAction={(id) => navigate("actions", id)} />}
        {view === "agents" && <AgentsView client={client} principal={principal} />}
        {view === "policies" && <PoliciesView client={client} role={principal.role} />}
        {view === "runtime" && <RuntimeView client={client} principal={principal} />}
        {view === "gateway" && <GatewayInventory client={client} />}
        {(view === "actions" || view === "approvals" || view === "verification" || view === "gateway") && (
          <ActionsView key={view} client={client} mode={view} initialAction={selectedAction} />
        )}
        {view === "audit" && <AuditView client={client} role={principal.role} />}
        {view === "investigations" && <Investigations client={client} role={principal.role} openAction={(id) => navigate("actions", id)} />}
        {view === "organization" && <Organization client={client} principal={principal} />}
      </div>
    </main>
    <dialog ref={dialog} className="ent-command" aria-labelledby="workspace-search-label">
      <div className="ent-command-heading"><label id="workspace-search-label" htmlFor="workspace-search">Find a workspace view</label>
        <button type="button" onClick={() => dialog.current?.close()}>Close</button></div>
      <input id="workspace-search" ref={searchInput} type="search" value={query} onChange={(event) => setQuery(event.target.value)} />
      <div className="ent-command-results">
        {destinations.filter((item) => (item.name + " " + item.summary).toLowerCase().includes(query.toLowerCase().trim()))
          .map(({ id, name, icon: Icon }) => <button key={id} type="button" onClick={() => navigate(id)}><Icon size={18} />{name}</button>)}
      </div>
    </dialog>
  </div>;
}
