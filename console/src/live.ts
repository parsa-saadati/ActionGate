import { persian, digits } from "./language";
import { useCallback, useEffect, useRef, useState } from "react";

export const labels = {
  succeeded: "Succeeded",
  rejected: "Rejected",
  failed_fast: "Failed",
  dlq: "Dead letter",
  awaiting_approval: "Pending",
  expired: "Expired",
  outcome_unknown: "Unknown",
  queued: "Queued",
  executing: "Executing",
};
export type Status = keyof typeof labels;
export const clock = (time: number) =>
  new Date(time).toLocaleTimeString("en-GB", { hour12: false });
export const stamp = (time: number) => clock(time).slice(0, 5);
export const money = (amount: number, currency = "USD") =>
  persian && currency === "USD"
    ? digits(amount.toLocaleString("en-US")) + " دلار"
    : amount.toLocaleString("en-US", { style: "currency", currency });
export const scenarios = {
  success: "Successful refund",
  high_refund: "High-value refund",
  rate_limit: "Rate limit · 429",
  unavailable: "Service unavailable · 503",
  timeout: "Gateway timeout",
  lost_response: "Lost response",
  circuit_trip: "Trip circuit breaker",
};
export type Scenario = keyof typeof scenarios;
export const descriptions: Record<Scenario, string> = {
  success: "Send an $80 refund through the current rules.",
  high_refund: "Submit $150 for a policy check. The default limit is $100.",
  rate_limit: "Respect Retry-After before sending the next attempt.",
  unavailable: "Exhaust the retry budget and send the refund to dead letters.",
  timeout: "Recover after the simulator confirms a timeout before the refund.",
  lost_response: "Recover the saved result using the same upstream key.",
  circuit_trip: "Trigger five failures and pause new calls to the simulator.",
};
type Attempt = {
  attempt_number: number;
  latency_ms: number;
  outcome: string;
  upstream_status_code?: number;
  next_retry_at?: string;
};
type Item = {
  action_id: string;
  agent_id: string;
  status: Status;
  version: number;
  created_at: string;
  replay_of?: string;
  request: {
    method: string;
    target_url: string;
    idempotency_key?: string;
    body: { amount?: number; currency?: string };
  };
  history: { status: Status; time: string }[];
  attempts: Attempt[];
  approval?: { id: string; expires_at: string; review_note?: string };
  letter?: { id: string; reason: string; count: number };
  response_body?: unknown;
};
export type Action = Omit<Item, "history"> & {
  id: string;
  agent: string;
  method: string;
  path: string;
  time: number;
  original?: string;
  amount?: number;
  latency: number;
  child?: string;
  blocked?: boolean;
  history: { status: Status; time: number; detail?: string }[];
};
type Policy = {
  id: string;
  rule: {
    name: string;
    priority: number;
    effect: string;
    is_active?: boolean;
    match: {
      method: string;
      target_pattern: string;
      conditions: { field: string; op: string; value: number }[];
    };
  };
};
type Snapshot = {
  role: "visitor" | "operator";
  environment_id: string;
  expires_at: string;
  policies: Policy[];
  circuit: { state: string; open_until?: string; failures: number };
  items: Item[];
  related?: Item[];
  next_cursor: string | null;
};

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    public actionId?: string,
  ) {
    super(
      (
        {
          approval_closed: "This review is already closed.",
          replay_blocked: "This replay is already linked or unavailable.",
          policy_denied: "Blocked by the current policy.",
          invalid_request: "Check the submitted values.",
          rate_limited: "Request limit reached. Wait a minute and try again.",
          forbidden: "Check the demo setting and allowed origin.",
          unauthorized: "Session unavailable. Reconnect to continue.",
          session_expired: "This session has expired.",
        } as Record<string, string>
      )[code] ?? "Gateway unavailable. Try again.",
    );
  }
}
export async function api<T = unknown>(
  path: string,
  method = "GET",
  body?: unknown,
  key?: string,
): Promise<T> {
  const res = await fetch("/v1/" + path, {
    method,
    cache: "no-store",
    headers: {
      ...(body ? { "Content-Type": "application/json" } : {}),
      ...(key ? { "Idempotency-Key": key } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = res.status === 204 ? null : await res.json();
  if (!res.ok) throw new ApiError(res.status, data.code, data.action_id);
  return data;
}

function adapt(s: Snapshot): Action[] {
  const children = new Map<string, Item>();
  for (const a of s.items)
    if (a.replay_of && !children.has(a.replay_of)) children.set(a.replay_of, a);
  return s.items.map((a) => {
    const child = children.get(a.action_id);
    let index = 0;
    const history = a.history.map((e) => {
      let detail: string | undefined;
      if (e.status === "executing") {
        const attempt = a.attempts[index++];
        if (attempt)
          detail = [
            "Attempt " + attempt.attempt_number,
            attempt.upstream_status_code
              ? "HTTP " + attempt.upstream_status_code
              : attempt.outcome,
            Math.round(attempt.latency_ms) + " ms",
          ].join(" · ");
      } else if (e.status === "queued" && index > 0) detail = "Retry scheduled";
      else if (e.status === "queued" && a.approval)
        detail = "Approved by reviewer";
      else if (e.status === "awaiting_approval")
        detail = "Human review required";
      return { status: e.status, time: Date.parse(e.time), detail };
    });
    return {
      ...a,
      id: a.action_id,
      method: a.request.method,
      path: a.request.target_url.startsWith("https://")
        ? a.request.target_url.slice(8)
        : new URL(a.request.target_url).pathname,
      time: Date.parse(a.created_at),
      agent:
        s.role === "visitor"
          ? "sandbox-agent"
          : "agent-" + a.agent_id.slice(-5),
      amount: a.request.body.amount,
      latency: Math.round(a.attempts.at(-1)?.latency_ms ?? 0),
      history,
      child: child?.action_id,
      original: a.replay_of,
      blocked:
        child && !["rejected", "expired", "failed_fast"].includes(child.status),
    };
  });
}

function visible(data: Snapshot) {
  return adapt({ ...data, items: [...data.items, ...(data.related ?? [])] });
}

export function useGateway(
  playing: boolean,
  selected: string,
  receipt: string,
) {
  const focus = useRef(selected);
  focus.current = selected;
  const [older, setOlder] = useState<Snapshot>();
  const [loadingPage, setLoadingPage] = useState(false);
  const navigation = useRef(0);
  const [state, setState] = useState<{ data: Snapshot; rows: Action[] }>();
  const [error, setError] = useState("");
  const [connected, setConnected] = useState(false);
  const serial = useRef(0);
  const reading = useRef(false);
  const resetPage = useCallback(() => {
    navigation.current++;
    setOlder(undefined);
    setLoadingPage(false);
  }, []);
  const refresh = useCallback(async (create = false, automatic = false) => {
    if (automatic && reading.current) return;
    reading.current = true;
    const id = ++serial.current;
    try {
      let data: Snapshot;
      try {
        const pin = focus.current;
        data = await api<Snapshot>(
          pin ? "console?focus=" + encodeURIComponent(pin) : "console",
        );
      } catch (e) {
        if (!create || !(e instanceof ApiError) || e.status !== 401) throw e;
        await api("sandbox/session", "POST");
        data = await api<Snapshot>("console");
      }
      if (id === serial.current) {
        setState({ data, rows: visible(data) });
        setError("");
      }
    } catch (e) {
      if (id === serial.current) {
        if (e instanceof ApiError && e.status === 401) setState(undefined);
        setError(e instanceof Error ? e.message : "Connection failed.");
      }
    } finally {
      if (id === serial.current) reading.current = false;
    }
  }, []);
  useEffect(() => {
    void refresh(true);
  }, [refresh]);
  const env = state?.data.environment_id;
  useEffect(resetPage, [env, resetPage]);
  const page = older && older.environment_id === env ? older : state?.data;
  const nextPage = async () => {
    if (!page?.next_cursor || loadingPage) return;
    const id = ++navigation.current;
    setLoadingPage(true);
    try {
      const next = await api<Snapshot>(
        "console?cursor=" + encodeURIComponent(page.next_cursor),
      );
      if (next.environment_id !== env)
        throw new Error("Session changed. Reconnect.");
      if (id === navigation.current) setOlder(next);
    } catch (e) {
      if (id === navigation.current) {
        if (e instanceof ApiError && e.status === 401) setState(undefined);
        setError(e instanceof Error ? e.message : "Connection failed.");
      }
    } finally {
      if (id === navigation.current) setLoadingPage(false);
    }
  };
  useEffect(() => {
    if (!env || !playing) return;
    const feed = new EventSource("/v1/actions/stream?mode=latest");
    let timer: number | undefined;
    function schedule() {
      if (timer === undefined)
        timer = window.setTimeout(() => {
          timer = undefined;
          void refresh(false, true);
        }, 350);
    }
    feed.onopen = () => {
      setConnected(true);
      schedule();
    };
    feed.addEventListener("action.changed", schedule);
    feed.onerror = () => {
      setConnected(false);
      schedule();
    };
    const poll = window.setInterval(schedule, 15000);
    return () => {
      feed.close();
      setConnected(false);
      clearTimeout(timer);
      clearInterval(poll);
    };
  }, [env, playing, refresh]);
  useEffect(() => {
    if (!state) return;
    const t = setTimeout(
      () => {
        setState(undefined);
        setError("This session has expired.");
      },
      Math.max(0, Date.parse(state.data.expires_at) - Date.now()),
    );
    return () => clearTimeout(t);
  }, [state]);
  // Exact receipt IDs have a scoped indexed lookup. Free text remains page-local.
  const [found, setFound] = useState<{
    env: string;
    id: string;
    rows: Action[];
    error?: boolean;
  }>();
  const checkReceipt =
    !!env &&
    !!receipt &&
    !page?.items.some((item) => item.action_id === receipt);
  useEffect(() => {
    if (!env || !checkReceipt) {
      setFound(undefined);
      return;
    }
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const snapshot = await api<Snapshot>(
          "console?focus=" + encodeURIComponent(receipt),
        );
        if (!active) return;
        if (snapshot.environment_id !== env) throw new Error("Session changed");
        setFound({ env, id: receipt, rows: visible(snapshot) });
      } catch {
        if (active) setFound({ env, id: receipt, rows: [], error: true });
      }
    }, 200);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [env, receipt, checkReceipt]);
  const lookup =
    checkReceipt && found?.id === receipt && found.env === env
      ? found
      : undefined;
  const live = state?.rows ?? [];
  const current = new Map(live.map((row) => [row.id, row]));
  const log = page && page !== state?.data ? visible(page) : live;
  for (const row of log) if (!current.has(row.id)) current.set(row.id, row);
  for (const row of lookup?.rows ?? [])
    if (!current.has(row.id)) current.set(row.id, row);
  const logRows = log
    .slice(0, page?.items.length)
    .map((row) => current.get(row.id)!);
  const match = current.get(receipt);
  if (checkReceipt && match) logRows.unshift(match);
  return {
    logRows,
    searching: checkReceipt && !lookup && !match,
    lookupFailed: lookup?.error && !match,
    inspectRows: [...current.values()],
    hasOlder: !!page?.next_cursor,
    viewingHistory: !!page && page !== state?.data,
    nextPage,
    resetPage,
    loadingPage,
    data: state?.data,
    rows: state?.rows ?? [],
    connected,
    refresh,
    error,
  };
}
