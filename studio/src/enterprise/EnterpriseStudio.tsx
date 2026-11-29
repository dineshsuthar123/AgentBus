import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Activity, BookOpen, CheckCheck, Command, Cpu, Fingerprint, Gauge, GitBranch, ListChecks, LockKeyhole, ScanLine, Settings, LogOut, Moon, Search, Server, ShieldCheck, Sun, Workflow } from "lucide-react";
import { createClient, resourceScopes, describeError, getBrowserBootstrap, type BrowserBootstrap, type BrowserCredentials, type Principal } from "./client";
import { ActionsView } from "./Actions";
import { AgentsView } from "./Agents";
import { PoliciesView } from "./Policies";
import { RuntimeView } from "./Runtime";
import { GatewayInventory, Investigations, Organization } from "./Security";
import { AuditView, Overview } from "./views";
import { VerifiedConnectors } from "./VerifiedConnectors";
import { ModelGovernance } from "./ModelGovernance";
import { canViewModelGovernance } from "./modelAccess";

const destinations = [
  { id: "overview", name: "Command center", summary: "Tenant activity and control status", icon: Gauge },
  { id: "agents", name: "Agent registry", summary: "Agent identities and capabilities", icon: GitBranch },
  { id: "policies", name: "Policy studio", summary: "Rules, versions and simulation", icon: ShieldCheck },
  { id: "gateway", name: "Gateway activity", summary: "Governed MCP requests", icon: Server },
  { id: "runtime", name: "Runtime", summary: "Workflows, workers, and job attempts", icon: Workflow },
  { id: "models", name: "Model governance", summary: "Model access, spending limits, and usage", icon: Cpu },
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

type Session = { credentials: string | BrowserCredentials; principal: Principal };

export function EnterpriseStudio() {
  const [session, setSession] = useState<Session | null>(null);
  const [browser, setBrowser] = useState<BrowserBootstrap | null>(null);
  const [notice, setNotice] = useState("");
  const [theme, setTheme] = useState<"dark" | "light">(
    () => window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark",
  );
  const current = useRef<Session["credentials"] | null>(null);
  const connect = useCallback((credentials: Session["credentials"], principal: Principal) => {
    current.current = credentials;
    setSession({ credentials, principal });
    setNotice("");
  }, []);
  const expire = useCallback((credentials: Session["credentials"]) => {
    if (current.current !== credentials) return;
    current.current = null;
    setSession(null);
    setNotice(typeof credentials === "string"
      ? "This access token expired or was revoked. Enter a valid token to reconnect."
      : "Your session expired or was revoked. Sign in again to reconnect.");
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    const url = new URL(window.location.href);
    const failed = url.searchParams.get("sign_in") === "failed";
    void getBrowserBootstrap(abort.signal).then((bootstrap) => {
      if (abort.signal.aborted) return;
      setBrowser(bootstrap);
      if (bootstrap.session) {
        connect({ csrfToken: bootstrap.session.csrf_token }, bootstrap.session.principal);
      } else if (failed) {
        setNotice("Sign-in failed. Check your organization and identity provider access.");
      }
      if (failed) {
        url.searchParams.delete("sign_in");
        window.history.replaceState(null, "", url);
      }
    }).catch((error: unknown) => {
      if (!abort.signal.aborted) setNotice(describeError(error));
    });
    return () => abort.abort();
  }, [connect]);
  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);
  const themeControl = <button className="ent-icon" type="button" aria-label={theme === "dark" ? "Use light theme" : "Use dark theme"} onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>
    {theme === "dark" ? <Sun size={18} /> : <Moon size={18} />}
  </button>;
  if (!session) return <ConnectScreen browser={browser} notice={notice} themeControl={themeControl} onConnect={connect} />;

  async function disconnect() {
    const credentials = current.current;
    if (credentials && typeof credentials !== "string") {
      try {
        await createClient(credentials, () => expire(credentials)).mutate("/v1/browser/logout", "POST", undefined);
      } catch (error) {
        if (current.current === credentials) setNotice(describeError(error));
        return;
      }
    }
    if (current.current === credentials) {
      current.current = null;
      setSession(null);
      setNotice("");
    }
  }

  return <Console session={session} expire={expire} themeControl={themeControl} notice={notice} onDisconnect={() => void disconnect()} />;
}

function Brand() {
  return <span className="ent-brand"><img src={mark} alt="" width="35" height="35" /><span><strong>Syndra</strong><small>Enterprise Studio</small></span></span>;
}

function ConnectScreen({ browser, notice, themeControl, onConnect }: {
  browser: BrowserBootstrap | null;
  notice: string;
  themeControl: React.ReactNode;
  onConnect: (token: string, principal: Principal) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const organization = useRef<HTMLInputElement>(null);

  function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const tenant = organization.current?.value.trim();
    if (tenant) window.location.assign("/v1/browser/login?" + new URLSearchParams({ organization: tenant }));
  }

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
      <section className="ent-connect" aria-labelledby="enterprise-sign-in">
        <LockKeyhole size={25} className="ent-accent" aria-hidden="true" />
        <h2 id="enterprise-sign-in">Connect to your organization</h2>
        {browser?.oidc_enabled && <form className="ent-form" onSubmit={login}>
          <label htmlFor="enterprise-organization">Organization ID</label>
          <input id="enterprise-organization" ref={organization} required pattern="[a-z][a-z0-9\-]{0,62}" maxLength={63} autoCapitalize="none" spellCheck={false} />
          <button className="ent-primary" type="submit">Sign in with your organization</button>
        </form>}
        {browser?.preview_token_allowed && <form className="ent-form" onSubmit={(event) => void connect(event)}>
          <label htmlFor="enterprise-token">Access token</label>
          <input id="enterprise-token" ref={input} type="password" required maxLength={8192} autoComplete="off" spellCheck={false} />
          <button className={browser.oidc_enabled ? "" : "ent-primary"} type="submit" disabled={busy}>{busy ? "Connecting?" : "Connect"}</button>
        </form>}
        {browser && !browser.oidc_enabled && !browser.preview_token_allowed && <p>Organization sign-in is unavailable.</p>}
        {!browser && !notice && <p role="status">Checking sign-in options?</p>}
        {(error || notice) && <p className="ent-error" role="alert">{error || notice}</p>}
      </section>
    </main>
  </div>;
}

function Console({ session, expire, themeControl, notice, onDisconnect }: {
  session: Session;
  expire: (credentials: Session["credentials"]) => void;
  themeControl: React.ReactNode;
  notice: string;
  onDisconnect: () => void;
}) {
  const { principal, credentials } = session;
  const client = useMemo(() => createClient(credentials, () => expire(credentials)), [credentials, expire]);
  const [requestedView, setView] = useState(currentView);
  const grants = resourceScopes(principal);
  const allowed = (grants.length
    ? destinations.filter((item) => ["agents", "actions", "approvals", "verification"].includes(item.id))
    : destinations).filter((item) => item.id !== "models" || canViewModelGovernance(principal));
  const view = allowed.some((item) => item.id === requestedView) ? requestedView : allowed[0].id;
  const [selectedAction, setSelectedAction] = useState("");
  const [query, setQuery] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const destination = allowed.find((entry) => entry.id === view)!;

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
      <a className="ent-home" href={"#" + allowed[0].id} onClick={(event) => { event.preventDefault(); navigate(allowed[0].id); }}><Brand /></a>
      <div className="ent-organization"><span>Organization</span><strong>{principal.tenant_id}</strong></div>
      <nav aria-label="Enterprise workspace">
        {allowed.map(({ id, name, icon: Icon }) => <a key={id} href={"#" + id} aria-current={view === id ? "page" : undefined}
          onClick={(event) => { event.preventDefault(); navigate(id); }}><Icon size={18} aria-hidden="true" />{name}</a>)}
      </nav>
      <div className="ent-session">
        <strong>{principal.id}</strong><span>{principal.role}</span>
        {grants.map(({ project, environment }) => (
          <small key={JSON.stringify([project, environment])}>{project} · {environment ?? "All environments"}</small>
        ))}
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
        {notice && <p role="alert" className="ent-error">{notice}</p>}
        <div className="ent-page-heading">
          <span className="ent-page-icon"><destination.icon size={23} aria-hidden="true" /></span>
          <div><h1 tabIndex={-1} ref={heading}>{destination.name}</h1><p>{destination.summary}</p></div>
          <a className="ent-api-link" href="/docs" target="_blank" rel="noreferrer"><BookOpen size={17} />API reference</a>
        </div>
        {view === "overview" && <Overview client={client} openAction={(id) => navigate("actions", id)} />}
        {view === "agents" && <AgentsView client={client} principal={principal} />}
        {view === "policies" && <PoliciesView client={client} role={principal.role} />}
        {view === "runtime" && <RuntimeView client={client} principal={principal} />}
        {view === "models" && <ModelGovernance client={client} principal={principal} />}
        {view === "gateway" && <>
          <GatewayInventory client={client} />
          {["owner", "admin", "security_admin", "operator", "auditor"].includes(principal.role) && <VerifiedConnectors client={client} />}
        </>}
        {(view === "actions" || view === "approvals" || view === "verification" || view === "gateway") && (
          <ActionsView key={view} client={client} mode={view} initialAction={selectedAction} role={principal.role} />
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
        {allowed.filter((item) => (item.name + " " + item.summary).toLowerCase().includes(query.toLowerCase().trim()))
          .map(({ id, name, icon: Icon }) => <button key={id} type="button" onClick={() => navigate(id)}><Icon size={18} />{name}</button>)}
      </div>
    </dialog>
  </div>;
}
