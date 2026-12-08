import { useCallback, useEffect, useRef, useState } from "react";
import { describeError, type Client } from "./client";

export function useRecords<T>(client: Client, path: string) {
  const [data, setData] = useState<T[] | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [updated, setUpdated] = useState<Date | null>(null);
  const refresh = useCallback(() => { setRevision((value) => value + 1); }, []);
  useEffect(() => {
    let controller: AbortController | undefined;
    function load() {
      if (controller) return;
      const request = new AbortController();
      controller = request;
      void client.list<T>(path, request.signal).then((items) => {
        if (request.signal.aborted) return;
        setData(items);
        setError("");
        setUpdated(new Date());
      }).catch((error: unknown) => {
        if (!request.signal.aborted) setError(describeError(error));
      }).finally(() => { controller = undefined; });
    }
    load();
    const interval = window.setInterval(() => { if (!document.hidden) load(); }, 15000);
    return () => { window.clearInterval(interval); controller?.abort(); };
  }, [client, path, revision]);
  return { data, error, refresh, updated };
}

export function useDetail<T>(client: Client, path: string, revision = 0) {
  const [state, setState] = useState<{ path: string; data?: T; error?: string }>();
  useEffect(() => {
    const controller = new AbortController();
    if (path) void client.get<T>(path, controller.signal).then((data) => {
      if (!controller.signal.aborted) setState({ path, data });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setState({ path, error: describeError(error) });
    });
    return () => controller.abort();
  }, [client, path, revision]);
  return state?.path === path ? state : undefined;
}

export function useMutation() {
  const started = useRef(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  async function run(action: () => Promise<unknown>, success = "") {
    if (started.current) return false;
    started.current = true;
    setPending(true);
    setError("");
    setMessage("");
    try {
      await action();
      setMessage(success);
      return true;
    } catch (caught) {
      setError(describeError(caught));
      return false;
    } finally {
      started.current = false;
      setPending(false);
    }
  }
  return { pending, error, message, run };
}

export function searchIncludes(query: string, values: (string | null | undefined)[]) {
  const text = values.filter(Boolean).join(" ").toLowerCase();
  return query.toLowerCase().trim().split(/\s+/).every((part) => text.includes(part));
}

export function field(data: FormData, name: string) {
  return String(data.get(name) ?? "").trim();
}
