import { useEffect, useState } from "react";
import { ArrowUpRight, BookOpen, Copy, Search } from "lucide-react";
import data from "./guides.json";
import recorder from "./art/recorder.webp";
import { docHref } from "./docLinks";

const base = import.meta.env.BASE_URL;
interface GuideSection {
  id: string;
  title: string;
  paragraphs: string[];
  commands?: { label: string; text: string }[];
  links?: { text: string; guide: string; anchor: string }[];
  external?: { text: string; url: string }[];
  sample?: string;
}
const guides: { slug: string; title: string; summary: string; sections: GuideSection[] }[] = data;

export function SiteHeader({ docs = false, platform = false }: { docs?: boolean; platform?: boolean }) {
  return <header className="site-mast">
    <a href={base} className="site-brand"><img src={`${base}syndra-mark.svg`} alt="" />Syndra</a>
    <nav aria-label="Main navigation">
      <a href={docs || platform ? base + "#local-install" : "#local-install"}>Skip to setup</a>
      <a href={base + "platform/"} aria-current={platform ? "page" : undefined}>Enterprise</a>
      <a href={docHref()} aria-current={docs ? "page" : undefined}><BookOpen size={15} />Docs</a>
    </nav>
  </header>;
}

export function SiteFooter() {
  return <footer className="site-endroll">
    <a href={base} className="site-brand"><img src={`${base}syndra-mark.svg`} alt="" />Syndra</a>
    <nav aria-label="Footer navigation">
      <a href={docHref()}>Docs</a>
      <a href={docHref("first-run")}>First run</a>
      <a href={base + "platform/"}>Enterprise</a>
      <a href="https://github.com/dineshsuthar123/AgentBus">Source <ArrowUpRight size={14} /></a>
    </nav>
  </footer>;
}

export function CommandBlock({ command, label, installation = false }: { command: string; label: string; installation?: boolean }) {
  const [status, setStatus] = useState("");
  const action = installation ? "Copy installation commands" : `Copy ${label} commands`;
  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setStatus(installation ? "Installation commands copied." : "Commands copied.");
    } catch {
      setStatus("Clipboard unavailable. Select the command text to copy it.");
    }
  }
  return <div className="command-block">
    <div className="command-heading"><span>{label}</span><button type="button" onClick={() => void copy()}><Copy size={14} />{action}</button></div>
    <pre className="showcase-command" tabIndex={0} aria-label={installation ? "Local installation commands" : label}><code>{command}</code></pre>
    <p className="copy-feedback" role="status">{status}</p>
  </div>;
}

export function Docs({ slug }: { slug?: string }) {
  const guide = guides.find((candidate) => candidate.slug === slug);
  const [query, setQuery] = useState("");
  const words = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const matches = guides.flatMap((candidate) => {
    const sections = candidate.sections.filter((section) => words.every((word) =>
      `${candidate.title} ${candidate.summary} ${JSON.stringify(section)}`.toLowerCase().includes(word)
    ));
    return sections.length ? [{ candidate, sections }] : [];
  });
  const showSearch = words.length > 0;

  useEffect(() => {
    document.title = guide ? `${guide.title} | Syndra Docs` : "Documentation | Syndra";
    const id = window.location.hash.slice(1);
    document.getElementById(id)?.scrollIntoView();
  }, [guide]);

  const sections = guide?.sections.map((section) => <a key={section.id} href={`#${section.id}`}>{section.title}</a>);
  return <div className="documentation site-material">
    <a href="#guide-content" className="skip-link">Skip to guide</a>
    <SiteHeader docs />
    <div className="docs-banner">
      <div><a className="docs-breadcrumb" href={docHref()}>Syndra Docs</a>
        <h1>{guide?.title ?? "Use Syndra"}</h1>
        <p>{guide?.summary ?? "Set up local Studio, inspect a verified run, or explore the enterprise developer preview."}</p>
      </div>
      <img src={recorder} width={440} height={260} alt="" />
    </div>
    <div className="docs-search">
      <Search size={19} aria-hidden="true" />
      <label htmlFor="docs-search">Search docs</label>
      <input id="docs-search" type="search" value={query} placeholder="Try “quickstart” or “update”" onChange={(event) => setQuery(event.target.value)} />
    </div>
    {showSearch && <section className="docs-results" aria-label="Search results">
      <p role="status">{matches.length ? `${matches.length} ${matches.length === 1 ? "guide" : "guides"} found` : "No matching guides"}</p>
      {matches.map(({ candidate, sections: hits }) => <div key={candidate.slug}>
        <h2><a href={docHref(candidate.slug)}>{candidate.title}</a></h2>
        <ul>{hits.map((section) => <li key={section.id}><a href={docHref(candidate.slug, section.id)}>{section.title}</a></li>)}</ul>
      </div>)}
    </section>}
    <div className="docs-layout">
      <aside className="docs-sidebar">
        <details className="docs-mobile-toc"><summary>Guides{guide ? " and sections" : ""}</summary>
          <nav aria-label="Guides">{guides.map((item) => <a key={item.slug} href={docHref(item.slug)} aria-current={slug === item.slug ? "page" : undefined}>{item.title}</a>)}</nav>
          {guide && <nav aria-label="On this page">{sections}</nav>}
        </details>
        <div className="docs-desktop-toc">
          <nav aria-label="Guides"><strong>Guides</strong>{guides.map((item) => <a key={item.slug} href={docHref(item.slug)} aria-current={slug === item.slug ? "page" : undefined}>{item.title}</a>)}</nav>
          {guide && <nav aria-label="On this page"><strong>On this page</strong>{sections}</nav>}
        </div>
      </aside>
      <main className="guide-content" id="guide-content" tabIndex={-1}>
        {guide ? guide.sections.map((section) => <section className="guide-section" key={section.id} id={section.id}>
          <h2><a href={`#${section.id}`}>{section.title}</a></h2>
          {section.paragraphs.map((paragraph) => <p key={paragraph}>{paragraph}</p>)}
          {section.commands?.map(({ label, text }) => <CommandBlock key={label} label={label} command={text} />)}
          {section.sample && <pre className="docs-output" tabIndex={0} aria-label="Expected output excerpt"><code>{section.sample}</code></pre>}
          {section.links?.map(({ text, guide, anchor }) => <p key={text}><a href={docHref(guide, anchor)}>{text}</a></p>)}
          {section.external?.map(({ text, url }) => <p key={text}><a href={url}>{text}</a></p>)}
        </section>) : <div className="guide-index">
          {guides.map((item) => <article key={item.slug}>
            <h2><a href={docHref(item.slug)}>{item.title}<ArrowUpRight size={18} aria-hidden="true" /></a></h2>
            <p>{item.summary}</p>
          </article>)}
        </div>}
      </main>
    </div>
    <SiteFooter />
  </div>;
}
