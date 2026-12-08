import { useEffect, useState } from "react";
import { ArrowRight, ArrowUpRight, Download, Moon, Sun } from "lucide-react";
import { WorkshopJourney } from "../components/WorkshopJourney";
import { CommandBlock, SiteFooter, SiteHeader } from "./Docs";
import { docHref } from "./docLinks";
import { InstallPrologue } from "./InstallPrologue";
import cartridge from "./art/cartridge.webp";
import ignition from "./art/ignition.webp";

const repository = "https://github.com/dineshsuthar123/AgentBus";

export function Showcase() {
  const [dark, setDark] = useState(false);
  const [platform, setPlatform] = useState<"windows" | "unix">("windows");
  const [simulation, setSimulation] = useState(false);
  const command = platform === "windows"
    ? 'python -m venv .venv\n.venv\\Scripts\\python.exe -m pip install "$HOME\\Downloads\\syndra-0.6.0b1-py3-none-any.whl[ide]"\n.venv\\Scripts\\syndra.exe studio --workspace .'
    : 'python3 -m venv .venv\n.venv/bin/python -m pip install "$HOME/Downloads/syndra-0.6.0b1-py3-none-any.whl[ide]"\n.venv/bin/syndra studio --workspace .';
  useEffect(() => { document.documentElement.dataset.theme = dark ? "dark" : "light"; }, [dark]);
  return <div className="connection-workshop public-showcase">
    <a className="skip-link" href="#local-install">Skip to local installation</a>
    <div className="site-material"><SiteHeader /></div>
    <main>
      <InstallPrologue />
      <section className="install-bay site-material" id="local-install" tabIndex={-1} aria-labelledby="install-heading">
        <div className="install-inner">
          <div className="install-title"><div><p className="film-kind">Local setup</p><h2 id="install-heading">Install <em>Syndra.</em></h2></div><a href={docHref("install")}>Installation docs <ArrowUpRight size={16} /></a></div>
          <div className="install-station">
            <figure className="runtime-chamber">
              <img src={simulation ? ignition : cartridge} alt="" width={720} height={630} />
              <figcaption>
                <div><p className="film-kind">Browser simulation</p><h3>Runtime chamber</h3></div>
                <p aria-live="polite">{simulation ? "Simulated health check complete." : "Standby. This preview runs in the browser."}</p>
                <button type="button" onClick={() => setSimulation((value) => !value)}>{simulation ? "Reset preview" : "Play setup preview"}</button>
              </figcaption>
            </figure>
            <div className="showcase-install">
              <h3>Install on your machine</h3>
              <p>This website is a local-only illustration, not a hosted executor. The commands below set up the real runtime.</p>
              <a className="wheel-link" href={`${repository}/releases`}><Download size={17} />View reviewed downloads<ArrowUpRight size={17} /></a>
              <p>Use Python 3.11 through 3.14 and Git on PATH. Save the reviewed wheel to Downloads and substitute its filename if needed.</p>
              <div className="showcase-platforms" role="group" aria-label="Installation platform"><button type="button" aria-pressed={platform === "windows"} onClick={() => setPlatform("windows")}>Windows</button><button type="button" aria-pressed={platform === "unix"} onClick={() => setPlatform("unix")}>macOS / Linux</button></div>
              {platform === "unix" && <p>Linux is in the release test matrix. The POSIX commands also apply to macOS, which is source guidance.</p>}
              <CommandBlock key={platform} installation command={command} label={platform === "windows" ? "PowerShell" : "POSIX shell"} />
              <div className="install-next"><a href={docHref("install", "verify")}>Verify Studio <ArrowRight size={15} /></a><a href={docHref("first-run")}>Run the calculator <ArrowRight size={15} /></a></div>
            </div>
          </div>
        </div>
      </section>
      <section id="workshop-demo" aria-label="Explore Syndra’s product demo">
        <div className="showcase-notice"><span>Explore a browser-only example of the workflow.</span><button type="button" aria-label={dark ? "Use light appearance" : "Use dark appearance"} onClick={() => setDark((value) => !value)}>{dark ? <Sun size={16} /> : <Moon size={16} />}{dark ? "Light" : "Dark"}</button></div>
        <WorkshopJourney entryActionLabel="Install locally" entry={<div className="showcase-install">
          <p className="eyebrow">Your execution boundary</p><h3>Use Syndra locally</h3>
          <a className="text-link" href="#local-install">Open setup <ArrowUpRight size={16} /></a>
          <a className="text-link" href={docHref()}>Read the docs <ArrowUpRight size={16} /></a>
        </div>} />
      </section>
    </main>
    <div className="site-material"><SiteFooter /></div>
  </div>;
}
