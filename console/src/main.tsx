import { t, digits, detail, persian, setLanguage } from "./language";
import { Copy, Languages, ShieldAlert } from "lucide-react";
import { Sandbox, Workbench } from "./Sandbox";
import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import * as Dialog from "@radix-ui/react-dialog";
import {
  Activity,
  LayoutDashboard,
  ListChecks,
  ScrollText,
  Archive,
  Waypoints,
  FlaskConical,
  Check,
  X,
  ChevronRight,
  RefreshCw,
  Play,
  Pause,
  ArrowUpRight,
  CircleDollarSign,
  Menu,
  Search,
  Box,
  Clock3,
  ShieldCheck,
  Radio,
  ArrowRight,
  Timer,
  RotateCcw,
  Plus,
} from "lucide-react";
import { Traffic } from "./Traffic";
import {
  api,
  ApiError,
  useGateway,
  descriptions,
  labels,
  money,
  clock,
  stamp,
  scenarios,
  type Action,
  type Scenario,
  type Status,
} from "./live";
import "@fontsource-variable/inter";
import "./styles.css";

const pages = [
  "Overview",
  "Action log",
  "Approvals",
  "Policies",
  "Dead letters",
  "Circuits",
  "Chaos Lab",
] as const;
const icons = [
  LayoutDashboard,
  Activity,
  ListChecks,
  ScrollText,
  Archive,
  Waypoints,
  FlaskConical,
];
type Page = (typeof pages)[number];

function normalize(text: string) {
  return text
    .trim()
    .toLowerCase()
    .replace(/[۰-۹٠-٩]/g, (d) => String(d.charCodeAt(0) & 15))
    .replace(/[٬,]/g, "");
}

function ActionLabel({ action }: { action: Action }) {
  const { amount, currency } = action.request.body;
  if (
    action.request.target_url.startsWith("https://") ||
    action.method !== "POST" ||
    amount === undefined ||
    !currency
  )
    return (
      <bdi dir="ltr">
        {action.method} {action.path}
      </bdi>
    );
  return (
    <>
      {t("Refund")} {money(amount, currency)}
    </>
  );
}

function Badge({ status }: { status: Status }) {
  return (
    <span className={"badge " + status}>
      <i />
      {t(labels[status])}
    </span>
  );
}
function Logo() {
  return (
    <div className="brand">
      <svg
        width="30"
        height="32"
        viewBox="0 0 32 32"
        fill="none"
        aria-hidden="true"
      >
        <path d="M2 25V9L16 2L30 9V25L24 28V12L16 8L8 12V28Z" fill="#68e0c3" />
        <path d="M12 30V15L20 11V26Z" fill="#a2f5df" />
      </svg>
      ActionGate
    </div>
  );
}
function App() {
  const [fa, setFa] = useState(persian);
  const language = (
    <button
      className="language"
      aria-label={fa ? "English" : "فارسی"}
      onClick={() => {
        setLanguage(!fa);
        setFa(!fa);
      }}
    >
      <Languages />
      {fa ? "EN" : "فارسی"}
    </button>
  );
  const [page, setPage] = useState<Page>("Overview");
  const [now, setNow] = useState(Date.now);

  const [query, setQuery] = useState("");
  const receipt =
    /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(
      normalize(query),
    )
      ? normalize(query)
      : "";
  const [selected, select] = useState("");
  const [playing, setPlaying] = useState(true);
  const [menu, setMenu] = useState(false);
  const {
    data,
    rows,
    connected,
    refresh,
    error,
    logRows,
    inspectRows,
    hasOlder,
    viewingHistory,
    nextPage,
    resetPage,
    loadingPage,
    searching,
    lookupFailed,
  } = useGateway(playing, selected, receipt);
  const visitor = data?.role === "visitor";
  const guard = data?.policies.find(
    (p) => p.rule.name === "refund-high-value-guard",
  );
  const threshold = guard?.rule.match.conditions.find(
    (c) => c.field === "body.amount" && c.op === "gt",
  )?.value;
  const [limit, setLimit] = useState("");
  const [dry, setDry] = useState("150");
  const [decision, setDecision] = useState("");
  const [busy, setBusy] = useState(false);
  const [replayKey, setReplayKey] = useState("");
  const openUntil = Date.parse(data?.circuit.open_until ?? "");
  const circuitOpen = data?.circuit.state === "open";
  const [filter, setFilter] = useState("");
  const [size, setSize] = useState(25);
  const [edited, edit] = useState("");
  const [notice, notify] = useState("");
  const [reset, askReset] = useState(false);
  const [scenario, setScenario] = useState<Scenario>("high_refund");
  const [customAmount, setAmount] = useState("150");
  const active = inspectRows.find((a) => a.id === selected);
  const pending = rows.filter((a) => a.status === "awaiting_approval");
  const dead = rows.filter((a) => a.letter);

  const overview = page === "Overview";
  const unknown = rows.filter((a) => a.status === "outcome_unknown");
  const fresh = visitor && rows.length === 0;
  useEffect(() => {
    if (!overview || selected || reset || menu) return;
    function handle(event: KeyboardEvent) {
      if (
        event.key === "/" &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey
      ) {
        event.preventDefault();
        go("Action log");
      }
    }
    window.addEventListener("keydown", handle);
    return () => window.removeEventListener("keydown", handle);
  }, [overview, selected, reset, menu]);

  function go(p: Page) {
    resetPage();
    setMenu(false);
    setPage(p);
    select("");
    setQuery("");
    setFilter("");
    setSize(25);
    window.scrollTo(0, 0);
  }
  function inspect(a: Action) {
    select(a.id);
    setReplayKey(crypto.randomUUID());
    edit(JSON.stringify(a.request.body, null, 2));
  }
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    if (!notice) return;
    const t = setTimeout(() => notify(""), 4000);
    return () => clearTimeout(t);
  }, [notice]);
  useEffect(() => {
    setLimit(threshold === undefined ? "" : String(threshold));
  }, [threshold, data?.environment_id]);
  useEffect(() => {
    if (page !== "Policies" || !data) return;
    if (!Number.isSafeInteger(+dry) || +dry <= 0) {
      setDecision("Enter a positive integer");
      return;
    }
    let current = true;
    setDecision("Evaluating…");
    const id = setTimeout(
      () =>
        void api<{ effect: string }>("policies/dry-run", "POST", {
          target_url: "http://chaos-upstream:8000/api/refunds",
          method: "POST",
          body: { amount: +dry, currency: "USD" },
        })
          .then((r) => {
            if (current) setDecision(r.effect);
          })
          .catch((e) => {
            if (current) setDecision(e.message);
          }),
      300,
    );
    return () => {
      current = false;
      clearTimeout(id);
    };
  }, [dry, threshold, page, data?.environment_id]);
  useEffect(() => {
    if (
      !data ||
      !playing ||
      !(
        circuitOpen ||
        page === "Circuits" ||
        rows.some((a) => ["executing", "queued"].includes(a.status))
      )
    )
      return;
    const t = setTimeout(() => void refresh(false, true), 2000);
    return () => clearTimeout(t);
  }, [data, playing, page, circuitOpen, refresh]);
  async function perform(task: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    notify("");
    try {
      await task();
    } catch (e) {
      notify(e instanceof Error ? e.message : "Request failed");
      if (e instanceof ApiError && e.actionId) select(e.actionId);
    } finally {
      await refresh();
      setBusy(false);
    }
  }
  async function copy(value: string, message: string) {
    try {
      await navigator.clipboard.writeText(value);
      notify(message);
    } catch {
      notify("Select and copy the text manually.");
    }
  }
  function review(a: Action, allow: boolean) {
    if (!a.approval) return;
    const path =
      "approvals/" + a.approval.id + (allow ? "/approve" : "/reject");
    void perform(async () => {
      await api(path, "POST", {});
      notify(allow ? "Action approved" : "Action rejected");
      setPlaying(true);
    });
  }
  function resetCircuit() {
    void perform(async () => {
      await api("circuits/chaos-upstream/reset", "POST");
      notify("Circuit reset");
    });
  }
  function savePolicy() {
    if (!guard) return;
    const match = guard.rule.match;
    void perform(async () => {
      await api("policies/" + guard.id, "PATCH", {
        match: {
          ...match,
          conditions: match.conditions.map((c) =>
            c.field === "body.amount" && c.op === "gt"
              ? { ...c, value: +limit }
              : c,
          ),
        },
      });
      notify("Refund policy saved");
    });
  }
  function run(
    chosen: Scenario = scenario,
    amount = chosen === "high_refund" ? 150 : 80,
  ) {
    void perform(async () => {
      const reply = await api<{ action_ids: string[] }>(
        "chaos/run-scenario",
        "POST",
        { scenario: chosen, amount },
      );
      setPlaying(true);
      select(reply.action_ids[0]);
      setReplayKey(crypto.randomUUID());
      edit(JSON.stringify({ amount, currency: "USD" }, null, 2));
    });
  }
  function replay(a: Action) {
    if (!a.letter || a.blocked) return;
    let body;
    try {
      body = JSON.parse(edited);
    } catch {
      return notify("Enter a valid JSON object.");
    }
    if (!body || Array.isArray(body) || typeof body !== "object")
      return notify("Enter a valid JSON object.");
    if (
      !a.request.target_url.startsWith("https://") &&
      (!Number.isSafeInteger(body?.amount) ||
        body.amount < 1 ||
        !/^[A-Z]{3}$/.test(body.currency) ||
        Object.keys(body).length !== 2)
    )
      return notify(
        "Use a positive integer amount and a three-letter currency.",
      );
    const path = "dlq/" + a.letter.id + "/replay";
    void perform(async () => {
      const reply = await api<{ action_id: string }>(
        path,
        "POST",
        { body },
        replayKey,
      );
      setPlaying(true);
      select(reply.action_id);
      setReplayKey(crypto.randomUUID());
      notify("Replay submitted for policy check");
    });
  }
  async function restart() {
    if (busy) return;
    setBusy(true);
    try {
      await api("sandbox/session", "DELETE");
      askReset(false);
      go("Overview");
      setPlaying(true);
      setDry("150");
      await refresh(true);
    } catch (e) {
      notify(e instanceof Error ? e.message : "Could not reset sandbox");
    } finally {
      setBusy(false);
    }
  }
  if (!data)
    return (
      <div className="connecting">
        <Logo />
        <p>{t(error || "Connecting to the gateway…")}</p>
        {error && (
          <button className="primary" onClick={() => void refresh(true)}>
            {t("Reconnect")}
          </button>
        )}
      </div>
    );
  const matches = overview
    ? rows
    : logRows.filter(
        (a) =>
          (!filter || a.status === filter) &&
          normalize(
            [
              a.id,
              a.request.idempotency_key ?? "",
              a.agent_id,
              a.agent,
              a.method,
              a.path,
              labels[a.status],
              t(labels[a.status]),
              t(a.agent),
              String(a.amount ?? ""),
            ].join(" "),
          ).includes(normalize(query)),
      );
  const reviewButtons = (a: Action) => (
    <div className="flex gap-2 decisions">
      <button
        className="secondary"
        disabled={busy}
        onClick={() => review(a, false)}
      >
        <X />
        {t("Reject")}
      </button>
      <button
        className="approve"
        disabled={busy}
        onClick={() => review(a, true)}
      >
        <Check />
        {t("Approve")}
      </button>
    </div>
  );
  function renderPanel(page: Page) {
    if (!data) return null;
    const overview = page === "Overview";
    return (
      <>
        {" "}
        <div className={overview ? "lower" : ""}>
          {(overview || page === "Action log") && (
            <section className="panel feed">
              <div className="sectionTitle">
                <h2>
                  <Radio />{" "}
                  {t(
                    overview
                      ? "Recent actions"
                      : viewingHistory
                        ? "History"
                        : "All actions",
                  )}
                </h2>
                {overview ? (
                  <button className="link" onClick={() => go("Action log")}>
                    {t("View all")} <ArrowUpRight />
                  </button>
                ) : (
                  <span>
                    {digits(matches.length)}{" "}
                    {t(hasOlder || viewingHistory ? "on this page" : "results")}
                  </span>
                )}
              </div>
              {!overview && (
                <div className="filters">
                  <label>
                    <Search />
                    <input
                      autoFocus
                      aria-label={t("Search actions or agents")}
                      placeholder={t("Search actions or agents")}
                      value={query}
                      onChange={(e) => {
                        setQuery(e.target.value);
                        setSize(25);
                      }}
                    />
                    {query && (
                      <button
                        className="clearQuery"
                        onClick={() => setQuery("")}
                        aria-label={t("Clear search")}
                      >
                        <X />
                      </button>
                    )}
                  </label>
                  <select
                    aria-label={t("Status")}
                    value={filter}
                    onChange={(e) => {
                      setFilter(e.target.value);
                      setSize(25);
                    }}
                  >
                    <option value="">{t("All statuses")}</option>
                    {Object.entries(labels).map(([v, l]) => (
                      <option value={v} key={v}>
                        {t(l)}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              {!overview && (hasOlder || viewingHistory) && (
                <p className="searchScope">
                  {t(
                    "Paste a full action ID to search history. Other filters apply to this page.",
                  )}
                </p>
              )}
              <div className="tr head">
                <span>{t("Time")}</span>
                <span>{t("Action")}</span>
                <span>{t("Agent")}</span>
                <span>{t("Status")}</span>
                <span />
              </div>
              {(overview ? rows : matches)
                .slice(0, overview ? 8 : size)
                .map((a) => (
                  <button className="tr" key={a.id} onClick={() => inspect(a)}>
                    <time>{digits(clock(a.time))}</time>
                    <span className="route" title={a.method + " " + a.path}>
                      {a.method === "POST" &&
                      !a.request.target_url.startsWith("https://") &&
                      a.amount !== undefined &&
                      a.request.body.currency ? (
                        <span className="refundLabel">
                          <CircleDollarSign />
                          <ActionLabel action={a} />
                        </span>
                      ) : (
                        <bdi dir="ltr">
                          <b className={a.method}>{a.method}</b>
                          {a.path}
                        </bdi>
                      )}
                      <small>
                        {digits(clock(a.time))} · {t(a.agent)}
                      </small>
                    </span>
                    <span className="agent">{t(a.agent)}</span>
                    <Badge status={a.status} />
                    <ChevronRight />
                  </button>
                ))}
              {!(overview ? rows : matches).length && (
                <p>
                  {t(
                    searching
                      ? "Looking up action…"
                      : lookupFailed
                        ? "Lookup failed. Try again."
                        : !rows.length && visitor
                          ? "Run a scenario to see its decisions and attempts here."
                          : "No matching actions.",
                  )}
                </p>
              )}
              {!overview && matches.length > size && (
                <button className="more" onClick={() => setSize((s) => s + 25)}>
                  {t("Show more")}
                </button>
              )}
              {!overview && (hasOlder || viewingHistory) && (
                <div className="flex flex-wrap items-center justify-between gap-3 p-4">
                  {viewingHistory && (
                    <button
                      className="link"
                      onClick={() => {
                        resetPage();
                        setSize(25);
                      }}
                    >
                      {t("Latest actions")}
                    </button>
                  )}
                  {hasOlder && (
                    <button
                      className="link"
                      disabled={loadingPage}
                      onClick={() => {
                        void nextPage();
                        setSize(25);
                      }}
                    >
                      {t(loadingPage ? "Loading…" : "Older actions")}
                    </button>
                  )}
                </div>
              )}
            </section>
          )}
          {(overview || page === "Approvals") && (
            <section className="panel reviews">
              <div className="sectionTitle">
                <h2>
                  <ListChecks /> {t("Approval queue")}{" "}
                  <b>{digits(pending.length)}</b>
                </h2>
                {overview && (
                  <button
                    aria-label={t("Open approvals")}
                    onClick={() => go("Approvals")}
                  >
                    <ArrowUpRight />
                  </button>
                )}
              </div>
              {!pending.length && (
                <p>{t("All caught up. No pending approvals.")}</p>
              )}
              {pending.slice(0, overview ? 3 : pending.length).map((a) => (
                <article key={a.id}>
                  <button className="row" onClick={() => inspect(a)}>
                    <CircleDollarSign />
                    <div>
                      <ActionLabel action={a} />
                      <small>{t(a.agent)}</small>
                    </div>
                    <span className="remaining">
                      <Timer />
                      {digits(
                        Math.max(
                          1,
                          Math.ceil(
                            (Date.parse(a.approval?.expires_at ?? "") - now) /
                              60000,
                          ),
                        ),
                      )}
                      {fa ? " د" : "m"}
                    </span>
                  </button>
                  {reviewButtons(a)}
                </article>
              ))}
            </section>
          )}
        </div>
        {page === "Dead letters" && (
          <section className="panel">
            <div className="sectionTitle">
              <h2>{t("Confirmed failures")}</h2>
              <span>
                {digits(dead.length)} {t("unresolved")}
              </span>
            </div>
            {dead.map((a) => (
              <button className="item" key={a.id} onClick={() => inspect(a)}>
                <Archive />
                <ActionLabel action={a} />
                <span>
                  {detail(
                    a.blocked ? "Replay in progress" : (a.letter?.reason ?? ""),
                  )}
                </span>
                <ChevronRight />
              </button>
            ))}
            {!dead.length && <p>{t("No unresolved failures.")}</p>}
          </section>
        )}
        {page === "Policies" && (
          <div className="settings">
            <section className="panel form">
              <h2>
                <ShieldCheck /> {t("Refund approval")}
              </h2>
              <p>
                {fa
                  ? "بازپرداخت‌های بالاتر از این سقف باید تأیید شوند. سقف فعلی"
                  : "Human approval is required above the current limit of"}{" "}
                {threshold === undefined ? "—" : money(threshold)}.
              </p>
              <label>
                {t("Limit in USD")}
                <input
                  type="number"
                  value={limit}
                  onChange={(e) => setLimit(e.target.value)}
                />
              </label>
              <button
                className="primary"
                disabled={
                  busy ||
                  !guard ||
                  !Number.isSafeInteger(+limit) ||
                  +limit < 1 ||
                  +limit > 1e9
                }
                onClick={savePolicy}
              >
                {t("Save policy")}
              </button>
              <hr />
              <h2>{t("Policy order")}</h2>
              {data.policies.map((p) => (
                <div className="rule" key={p.id}>
                  <span>{t(p.rule.name)}</span>
                  <small>
                    {t(
                      p.rule.is_active === false ? "Inactive" : p.rule.effect,
                    ).replaceAll("_", " ")}
                  </small>
                </div>
              ))}
            </section>
            <section className="panel form">
              <h2>{t("Dry run")}</h2>
              <p>
                {fa
                  ? "نتیجهٔ قانون ذخیره‌شده را بدون اجرای بازپرداخت ببینید."
                  : "Evaluate a sample refund against the saved rule without executing it."}
              </p>
              <label>
                {t("Refund amount in USD")}
                <input
                  type="number"
                  value={dry}
                  onChange={(e) => setDry(e.target.value)}
                />
              </label>
              <output>{t(decision)}</output>
            </section>
          </div>
        )}
        {page === "Circuits" && (
          <section className="panel form">
            <h2>
              <Waypoints /> chaos-upstream
            </h2>
            <p>
              {circuitOpen
                ? fa
                  ? "مدار باز است. بررسی مجدد تا " +
                    digits(Math.max(0, Math.ceil((openUntil - now) / 1000))) +
                    " ثانیهٔ دیگر"
                  : "Open · Probe in " +
                    Math.max(0, Math.ceil((openUntil - now) / 1000)) +
                    " seconds"
                : t(
                    data.circuit.state === "half_open"
                      ? "Half open · One probe allowed"
                      : "Closed · Ready for requests",
                  )}
            </p>
            <p>
              {t("Consecutive failures")} · {digits(data.circuit.failures)}
            </p>
            <button
              disabled={busy || data.circuit.state === "closed"}
              className="secondary"
              onClick={resetCircuit}
            >
              <RefreshCw />
              {t("Reset circuit")}
            </button>
          </section>
        )}
        {page === "Chaos Lab" && (
          <section className="panel form">
            <h2>
              <FlaskConical /> {t("Simulate a refund")}
            </h2>
            <p>
              {t("Use the simulator to explore a refund. No money moves.")}{" "}
              {circuitOpen
                ? t("The circuit is open. New actions will queue.")
                : ""}
            </p>
            <div className="scenarios">
              {Object.entries(scenarios).map(([s, title]) => (
                <button
                  aria-pressed={s === scenario}
                  key={s}
                  onClick={() => {
                    setScenario(s as Scenario);
                    setAmount(s === "high_refund" ? "150" : "80");
                  }}
                >
                  <span>
                    {t(title)}
                    <small>
                      {s === "high_refund" || s === "success"
                        ? fa
                          ? "مبلغ پیش‌فرض قابل تغییر است."
                          : "Change the preset amount before sending."
                        : t(descriptions[s as Scenario])}
                    </small>
                  </span>
                  {s === scenario ? <Check /> : <Plus />}
                </button>
              ))}
            </div>
          </section>
        )}
      </>
    );
  }
  return (
    <div className="shell">
      {menu && (
        <button
          aria-label={t("Close navigation")}
          className="scrim"
          onClick={() => setMenu(false)}
        />
      )}
      <aside className={menu ? "visible" : ""}>
        <Logo />
        <nav>
          {pages.map((p, i) => {
            if (!visitor && p === "Chaos Lab") return null;
            const Icon = icons[i];
            const count = i === 2 ? pending.length : i === 4 ? dead.length : 0;
            return (
              <div key={p}>
                {(i === 0 || i === 3 || i === 6) && (
                  <div className="groupTitle">
                    {t(i === 0 ? "Monitor" : i === 3 ? "Manage" : "Developer")}
                  </div>
                )}
                <button
                  aria-current={page === p ? "page" : undefined}
                  onClick={() => go(p)}
                >
                  <Icon />
                  {t(p)}
                  {count > 0 && <b>{digits(count)}</b>}
                </button>
              </div>
            );
          })}
        </nav>
        <div className="bottom">
          {visitor && (
            <button
              className="reset"
              onClick={() => {
                askReset(true);
                setMenu(false);
              }}
            >
              <RotateCcw />
              {t("Reset demo")}
            </button>
          )}
          <div className="workspace">
            <Box />
            <div>
              {t(visitor ? "Private sandbox" : "Operator")}
              <small>
                {t("Expires at")} {digits(stamp(Date.parse(data.expires_at)))}
              </small>
            </div>
          </div>
        </div>
      </aside>
      <main>
        <header>
          <div className="flex items-center gap-3">
            <button
              className="hamburger"
              aria-label={t("Open navigation")}
              onClick={() => setMenu(true)}
            >
              <Menu />
            </button>
            <h1>{t("Overview")}</h1>
          </div>
          <div className="flex items-center gap-3">
            {!fresh && (
              <button
                className="logSearch"
                aria-label={t("Search log")}
                onClick={() => go("Action log")}
              >
                <Search />
                <span>{t("Search log")}</span>
                <kbd>/</kbd>
              </button>
            )}
            {language}
            <button
              className="live"
              onClick={() => setPlaying((v) => !v)}
              aria-label={t(playing ? "Pause feed" : "Resume feed")}
            >
              <i className={playing && connected ? "led" : "off"} />
              {t(playing ? (connected ? "Live" : "Connecting") : "Paused")}
              {playing ? <Pause /> : <Play />}
            </button>
            {visitor && page !== "Chaos Lab" && (
              <button className="primary" onClick={() => go("Chaos Lab")}>
                <FlaskConical />
                {t("Run scenario")}
              </button>
            )}
          </div>
        </header>
        {error && (
          <p role="alert">
            {t(error)}{" "}
            <button className="link" onClick={() => void refresh()}>
              {t("Retry")}
            </button>
          </p>
        )}
        {unknown.length > 0 && (
          <button className="attention" onClick={() => inspect(unknown[0])}>
            <ShieldAlert />
            {t("Unknown outcomes")} ({digits(unknown.length)}){" "}
            <span>
              {t("Verify the result at the destination. Replay is blocked.")}
            </span>
            <ChevronRight />
          </button>
        )}
        {fresh ? (
          <Sandbox
            run={run}
            all={() => go("Chaos Lab")}
            busy={busy}
            threshold={threshold}
          />
        ) : (
          <Traffic
            rows={rows}
            now={now}
            env={data.next_cursor ? data.environment_id : undefined}
            playing={playing}
          />
        )}
        <Workbench
          limit={threshold}
          circuit={data.circuit.state}
          pending={pending.length}
          open={go}
        />
        {!fresh && renderPanel("Overview")}
      </main>
      <Dialog.Root
        open={!overview || !!active || reset}
        onOpenChange={(open) => {
          if (!open) {
            if (!active) go("Overview");
            select("");
            askReset(false);
          }
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="overlay" />
          <Dialog.Content
            key={active?.id ?? page}
            className={
              "drawer " +
              (active ? "record" : reset ? "confirm" : "sectionModal")
            }
            aria-describedby={undefined}
          >
            <Dialog.Close className="close" aria-label={t("Close")}>
              <X />
            </Dialog.Close>
            {!active && !reset && (
              <>
                <div className="modalHead">
                  <Dialog.Title>{t(page)}</Dialog.Title>
                  {language}
                </div>
                <div className="tabs" aria-label={t("Action menu")}>
                  {pages.slice(1).map((p) =>
                    visitor || p !== "Chaos Lab" ? (
                      <button
                        key={p}
                        aria-pressed={p === page}
                        onClick={() => go(p)}
                      >
                        {t(p)}
                      </button>
                    ) : null,
                  )}
                </div>
                <div className="pane">{renderPanel(page)}</div>
                {page === "Chaos Lab" && (
                  <div className="runBar">
                    <label className="labAmount">
                      {fa ? "مبلغ هر درخواست (دلار)" : "USD per action"}
                      <input
                        type="number"
                        dir="ltr"
                        min="1"
                        step="1"
                        value={customAmount}
                        onChange={(e) => setAmount(e.target.value)}
                      />
                    </label>
                    <button
                      className="primary"
                      disabled={
                        busy ||
                        !Number.isSafeInteger(+customAmount) ||
                        +customAmount < 1
                      }
                      onClick={() => run(scenario, +customAmount)}
                    >
                      <Play />
                      {t("Run scenario")}
                    </button>
                  </div>
                )}
              </>
            )}
            {reset && (
              <>
                <Dialog.Title>{t("Reset demo?")}</Dialog.Title>
                <p>
                  {fa
                    ? "نشست فعلی بسته می‌شود و دیگر به عملیات و قوانین آن دسترسی نخواهید داشت."
                    : "End this session and start a fresh private sandbox. You will lose access to the current actions and policies."}
                </p>
                <button className="primary" disabled={busy} onClick={restart}>
                  {t("Reset now")}
                </button>
              </>
            )}
            {active && (
              <>
                <Dialog.Title>{t("Action details")}</Dialog.Title>
                <button
                  className="copyId mono"
                  title={t("Copy ID")}
                  onClick={() => copy(active.id, "ID copied")}
                >
                  <Copy />
                  <bdi>{active.id}</bdi>
                </button>
                <div className="details">
                  <Badge status={active.status} />
                  {active.method === "POST" &&
                    !active.request.target_url.startsWith("https://") &&
                    active.amount !== undefined &&
                    active.request.body.currency && (
                      <strong className="reviewAmount">
                        <ActionLabel action={active} />
                      </strong>
                    )}
                  <b dir="ltr">
                    {active.method} {active.path}
                  </b>
                  <span>{t(active.agent)}</span>
                </div>
                {active.request.idempotency_key && (
                  <div className="keyRow">
                    <span>{t("Idempotency key")}</span>
                    <button
                      className="copyId mono"
                      aria-label={t("Copy operation key")}
                      onClick={() =>
                        copy(active.request.idempotency_key!, "Key copied")
                      }
                    >
                      <bdi>{active.request.idempotency_key}</bdi>
                      <Copy />
                    </button>
                  </div>
                )}
                {active.attempts.length > 0 && (
                  <small>
                    {t("Attempts")} · {digits(active.attempts.length)}　
                    {t("Last latency")} · {digits(active.latency)} {t("ms")}
                  </small>
                )}
                <div className="bodyGrid">
                  <div className="timeline">
                    <h3>{t("Timeline")}</h3>
                    {active.history.map((s, i) => (
                      <div className={"step " + s.status} key={i}>
                        <Clock3 />
                        <div>
                          {t(labels[s.status])}
                          {s.detail && <small>{detail(s.detail)}</small>}
                        </div>
                        <time>{digits(clock(s.time))}</time>
                      </div>
                    ))}
                    {active.original &&
                      inspectRows.some((r) => r.id === active.original) && (
                        <button
                          className="link"
                          onClick={() =>
                            inspect(
                              inspectRows.find(
                                (r) => r.id === active.original,
                              )!,
                            )
                          }
                        >
                          {t("Original action")} <ArrowRight />
                        </button>
                      )}
                    {active.child && (
                      <button
                        className="link"
                        onClick={() =>
                          inspect(
                            inspectRows.find((r) => r.id === active.child)!,
                          )
                        }
                      >
                        {t("Open replay")} <ArrowRight />
                      </button>
                    )}
                    {active.status === "outcome_unknown" && (
                      <p>
                        {t(
                          "Verify the result at the destination. Replay is blocked.",
                        )}
                      </p>
                    )}
                  </div>
                  <div className="payload">
                    <h3>
                      {active.letter && !active.blocked
                        ? t("Edit replay payload")
                        : t("Request body")}
                    </h3>
                    {active.letter && !active.blocked ? (
                      <>
                        <textarea
                          aria-label={t("Replay payload")}
                          value={edited}
                          onChange={(e) => edit(e.target.value)}
                        />
                        <button
                          className="primary"
                          disabled={busy}
                          onClick={() => replay(active)}
                        >
                          {t("Replay with policy check")}
                        </button>
                      </>
                    ) : (
                      <pre>{JSON.stringify(active.request.body, null, 2)}</pre>
                    )}
                    {active.response_body != null && (
                      <>
                        <h3>{t("Upstream response")}</h3>
                        <pre>
                          {JSON.stringify(active.response_body, null, 2)}
                        </pre>
                      </>
                    )}
                  </div>
                </div>
                {active.status === "awaiting_approval" && reviewButtons(active)}
              </>
            )}
            {notice && <p role="status">{t(notice)}</p>}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
      {notice && !active && overview && !reset && (
        <div className="toast" role="status">
          {t(notice)}
        </div>
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
