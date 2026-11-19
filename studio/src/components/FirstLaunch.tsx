import { useEffect, useRef, useState, type FormEvent } from "react";
import { StudioApiError, type OnboardingState, type StudioClient } from "../api/client";
import "./first-launch.css";

const deliveryMessage: Partial<Record<OnboardingState, string>> = {
  queued: "Thanks for sharing. Your emails are queued on this device. Keep Studio open or reopen it when you reconnect.",
  accepted: "Thanks for sharing. Your emails are queued with Syndra’s delivery service.",
  sent: "Thanks for sharing. The email provider accepted both messages for delivery.",
  unconfirmed: "Thanks for sharing. Syndra could not confirm both emails. Studio is ready to use.",
  expired: "The registration window expired and the pending contact details were cleared.",
  skipped: "Setup is complete. The calculator walkthrough is ready."
};

export function FirstLaunch({ client }: { client: StudioClient }) {
  const [state, setState] = useState<OnboardingState>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [answeredHere, setAnsweredHere] = useState(false);
  const [showReceipt, setShowReceipt] = useState(false);
  const next = useRef<HTMLAnchorElement>(null);
  const submitting = useRef(false);
  const waiting = state === "queued" || state === "accepted";

  useEffect(() => {
    const controller = new AbortController();
    void client.onboarding({ action: "visit" }, controller.signal)
      .then(({ state }) => {
        setState(state);
        setShowReceipt(state === "queued" || state === "accepted");
      }).catch(() => { /* Studio stays usable when local registration is unavailable. */ });
    return () => controller.abort();
  }, [client]);

  useEffect(() => {
    if (!waiting) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function synchronize() {
      try {
        const { state } = await client.onboarding({ action: "retry" }, controller.signal);
        if (!controller.signal.aborted) setState(state);
      } catch { /* A later visit or retry continues the durable submission. */ }
      if (!controller.signal.aborted) timer = window.setTimeout(() => void synchronize(), 8_000);
    }
    void synchronize();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [client, waiting]);

  useEffect(() => {
    if (answeredHere) next.current?.focus();
  }, [answeredHere]);

  async function choose(action: "share" | "skip", data?: FormData) {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setError("");
    try {
      const { state } = await client.onboarding(action === "share" ? {
        action, contact: { name: String(data?.get("name") ?? ""), email: String(data?.get("email") ?? "") }
      } : { action });
      setState(state);
      setAnsweredHere(true);
    } catch (err) {
      setError(err instanceof StudioApiError && err.status === 422
        ? "Enter a preferred name and a valid email address."
        : "Studio could not save your choice. Try again or open the walkthrough below.");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void choose("share", new FormData(event.currentTarget));
  }

  if (!state || state === "unavailable" || (!answeredHere && !showReceipt && ["skipped", "sent", "expired"].includes(state))) return null;
  return <section className="first-launch" aria-labelledby="first-launch-heading">
    <h2 id="first-launch-heading">First successful launch</h2>
    {state === "offer" ? <>
      <p id="first-launch-purpose">Share your name and email to let Dinesh know about your first successful launch and receive a one-time welcome email.</p>
      <form onSubmit={submit} aria-describedby="first-launch-purpose">
        <label>Preferred name<input name="name" autoComplete="nickname" required maxLength={80} /></label>
        <label>Email<input name="email" type="email" autoComplete="email" required maxLength={254} /></label>
        <div className="first-launch-actions">
          <button className="button button-primary" type="submit" disabled={busy}>Share and continue</button>
          <button type="button" disabled={busy} onClick={() => void choose("skip")}>Skip for now</button>
        </div>
        {error && <p role="alert">{error}</p>}
      </form>
    </> : <p role="status">{deliveryMessage[state]}</p>}
    <a ref={next} className="text-link" href="#/new?demo=calculator">Open the calculator walkthrough</a>
  </section>;
}
