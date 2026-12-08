import { useEffect, useState } from "react";
import { Activity, BookOpen, CheckCheck, Fingerprint, ShieldCheck } from "lucide-react";
import { SiteFooter, SiteHeader } from "./Docs";
import { docHref } from "./docLinks";
import recorder from "./art/recorder.webp";

const steps = [
  { name: "Intent", icon: Fingerprint, heading: "Capture the intended operation", text: "An agent asks to change a record. The action identifies the agent, target resource and exact operation inputs.", field: "requested operation", example: "Update record 41 to active" },
  { name: "Decision", icon: ShieldCheck, heading: "Apply policy before dispatch", text: "The policy authority determines whether the operation may proceed. An approval, when required, applies to the exact operation fingerprint.", field: "authorization decision", example: "Requires approval" },
  { name: "Dispatch", icon: Activity, heading: "Record the reported result", text: "After authorization, the connector runs the operation and reports its result. Its response provides dispatch evidence.", field: "connector response", example: "Request accepted" },
  { name: "Outcome", icon: CheckCheck, heading: "Compare the observed state", text: "For a connector with an independent observer, verification can compare the resource with the expected state. Where evidence is unavailable, the outcome can stay uncertain or unverifiable.", field: "independent observation", example: "Record 41 is active" },
];

export function Platform() {
  const [selected, setSelected] = useState(0);
  const step = steps[selected];
  useEffect(() => { document.title = "Enterprise preview | Syndra"; }, []);
  return <div className="site-material platform-showcase">
    <a className="skip-link" href="#platform-content">Skip to platform overview</a>
    <SiteHeader platform />
    <main id="platform-content" tabIndex={-1}>
      <section className="platform-hero">
        <div className="platform-hero-copy">
          <p className="film-kind">Syndra Enterprise preview</p>
          <h1>Agent actions,<br /><em>accounted for.</em></h1>
          <p>Apply policy before an agent acts. Trace approvals, dispatches, and evidence in a single operations workspace.</p>
          <a className="platform-cta" href={docHref("enterprise-preview")}><BookOpen size={19} aria-hidden="true" />Run the developer preview</a>
        </div>
        <figure><img src={recorder} width={620} height={360} alt="" /></figure>
      </section>
      <section className="platform-walkthrough" aria-labelledby="platform-walkthrough-title">
        <div><p className="film-kind">Illustrative walkthrough</p><h2 id="platform-walkthrough-title">From intent to outcome</h2><p>Explore four stages in the evidence record for one approved operation. The walkthrough runs in your browser.</p></div>
        <div className="platform-stepper" role="group" aria-label="Action evidence stages">
          {steps.map(({ name, icon: Icon }, index) => <button key={name} aria-pressed={selected === index} onClick={() => setSelected(index)} type="button"><Icon size={19} aria-hidden="true" />{name}</button>)}
        </div>
        <div className="platform-stage" aria-live="polite">
          <div><h3>{step.heading}</h3><p>{step.text}</p></div>
          <dl><dt>{step.field}</dt><dd>{step.example}</dd></dl>
        </div>
      </section>
      <section className="platform-boundaries" aria-labelledby="platform-paths-title">
        <h2 id="platform-paths-title">Choose a setup</h2>
        <div>
          <article><h3>Local Studio</h3><p>Install a reviewed Syndra wheel and run a calculator task against your own loopback daemon.</p><a href={docHref("install")}>Local installation</a></article>
          <article><h3>Enterprise developer preview</h3><p>Run the separate enterprise service and database in a development environment. Connect Enterprise Studio to its same-origin API.</p><a href={docHref("enterprise-preview", "boundary")}>Enterprise setup and trust boundaries</a></article>
        </div>
      </section>
    </main>
    <SiteFooter />
  </div>;
}
