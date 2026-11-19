import { useRef, useState } from "react";
import { ArrowDown, ArrowRight, Play } from "lucide-react";
import recorder from "./art/recorder.webp";
import escapement from "./art/escapement.webp";

const scenes = ["The incident", "The recording", "The source"];
const beats = [
  ["02:16:59", "Last green build. The same request completed in 84 ms."],
  ["02:17:00", "The timeout unit changed when the commit landed."],
  ["02:17:04", "The integration test sent a request."],
  ["02:17:05", "The client timed out at 30 ms. The reply arrived 54 ms later."]
];

export function InstallPrologue() {
  const [scene, setScene] = useState(0);
  const [beat, setBeat] = useState(3);
  const [after, setAfter] = useState(true);
  const heading = useRef<HTMLHeadingElement>(null);
  function showScene(index: number) {
    setScene(index);
    heading.current?.focus({ preventScroll: true });
  }
  return <section className="install-film" id="prologue" aria-labelledby="film-heading" data-scene={scene}>
    <div className="film-content">
      <div className="film-story">
        <p className="film-kind">{scene === 0 ? "Interactive prologue" : scene === 1 ? "The flight recorder" : "The timing mechanism"}</p>
        <h1 id="film-heading" ref={heading} tabIndex={-1}>{scene === 0 ? <>The last<br /><em>green build.</em></> : scene === 1 ? <>Rewind<br /><em>the failure.</em></> : <>One word<br /><em>changed time.</em></>}</h1>
        <p className="film-caption">{scene === 0 ? "At 02:17, a commit lands. The next build goes red. Somewhere in the code, one line tells you why." : scene === 1 ? "A request took 84 milliseconds. The client gave up at 30. Scrub back to see what changed." : "The number stayed the same. Its unit changed. Compare the two revisions to see why the build failed."}</p>
        {scene < 2 ? <button className="film-next" type="button" onClick={() => showScene(scene + 1)}>{scene === 0 ? <Play size={17} /> : <ArrowRight size={17} />}{scene === 0 ? "Enter the incident" : "Inspect the source"}</button> : <a className="film-next" href="#local-install"><ArrowDown size={17} />Enter setup</a>}
      </div>
      {scene === 1 && <div className="film-instrument recorder-instrument">
        <img src={recorder} alt="" width={550} height={310} />
        <div><p className="instrument-heading">Incident time <strong>{beats[beat][0]}</strong></p>
          <label htmlFor="flight-seek">Scrub the recording</label>
          <input id="flight-seek" type="range" min="0" max="3" value={beat} aria-valuetext={beats[beat][1]} onChange={(event) => setBeat(Number(event.target.value))} />
          <p aria-live="polite">{beats[beat][1]}</p>
        </div>
      </div>}
      {scene === 2 && <div className="film-instrument timing-instrument">
        <img src={escapement} alt="" width={550} height={310} />
        <div><p className="instrument-heading">client/RetryPolicy.java</p>
          <div className="film-choice" role="group" aria-label="Compare revisions">
            <button type="button" aria-pressed={!after} onClick={() => setAfter(false)}>Before</button>
            <button type="button" aria-pressed={after} onClick={() => setAfter(true)}>After</button>
          </div>
          <pre><code>{`requestTimeout(30, TimeUnit.${after ? "MILLISECONDS" : "SECONDS"});`}</code></pre>
          <p aria-live="polite">{after ? "The 30 ms deadline falls 54 ms before the reply." : "The 84 ms reply meets the 30 second deadline."}</p>
        </div>
      </div>}
    </div>
    <nav className="film-deck" aria-label="Story scenes">
      {scenes.map((name, index) => <button type="button" key={name} aria-pressed={scene === index} onClick={() => showScene(index)}><span>0{index + 1}</span>{name}</button>)}
    </nav>
  </section>;
}
