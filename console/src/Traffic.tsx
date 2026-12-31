import { t, digits, persian } from "./language";
import { useEffect, useState } from "react";
import { Activity, CheckCircle2, Hourglass, TriangleAlert } from "lucide-react";
import { api, stamp, type Action } from "./live";

const series = ["Succeeded", "Rejected", "Failed", "Other"];
const tones = ["#078674", "#7658cb", "#d74647", "#c2720f"];
type Totals = {
  environment_id: string;
  minutes: number;
  at: string;
  buckets: number[][];
  pending: number;
};
export function Traffic({
  rows,
  now,
  env,
  playing,
}: {
  rows: Action[];
  now: number;
  env?: string;
  playing: boolean;
}) {
  const [range, setRange] = useState(1);
  const [hover, setHover] = useState<number | null>(null);
  const [summary, setSummary] = useState<Totals>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!env) {
      setSummary(undefined);
      return;
    }
    let stopped = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const totals = await api<Totals>("console/traffic?minutes=" + range);
        if (totals.environment_id !== env || totals.minutes !== range)
          throw new Error();
        if (!stopped) {
          setSummary(totals);
          setFailed(false);
        }
      } catch {
        if (!stopped) setFailed(true);
      } finally {
        if (!stopped && playing) timer = window.setTimeout(poll, 5000);
      }
    };
    void poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [env, range, playing]);
  const live =
    env && summary?.environment_id === env && summary.minutes === range
      ? summary
      : undefined;
  const waiting = !!env && (!live || failed);
  if (live) now = Date.parse(live.at);
  const buckets =
    live?.buckets ?? Array.from({ length: 60 }, () => [0, 0, 0, 0]);
  let success = 0,
    failures = 0,
    total = 0;
  for (const a of env ? [] : rows) {
    const i = Math.max(0, Math.floor((now - a.time) / (range * 1000)));
    if (i >= 60) break;
    const c =
      a.status === "succeeded"
        ? 0
        : a.status === "rejected"
          ? 1
          : ["dlq", "failed_fast"].includes(a.status)
            ? 2
            : 3;
    buckets[59 - i][c]++;
    total++;
    if (c === 0) success++;
    if (c === 2) failures++;
  }
  if (live)
    for (const b of live.buckets) {
      success += b[0];
      failures += b[2];
      total += b.reduce((v, n) => v + n, 0);
    }
  const peak = Math.max(1, ...buckets.map((b) => b.reduce((x, y) => x + y, 0)));
  const tick = Math.ceil(peak / 4);
  const stats = [
    {
      name: "Total actions",
      value: total.toLocaleString("en-US"),
      icon: Activity,
      color: "#2462c3",
    },
    {
      name: "Success rate",
      value: total ? ((100 * success) / total).toFixed(1) + "%" : "—",
      icon: CheckCircle2,
      color: tones[0],
    },
    {
      name: "Awaiting approval",
      value:
        live?.pending ??
        rows.filter(
          (a) =>
            a.status === "awaiting_approval" && now - a.time < range * 60000,
        ).length,
      icon: Hourglass,
      color: tones[3],
    },
    {
      name: "Failed actions",
      value: failures,
      icon: TriangleAlert,
      color: tones[2],
    },
  ];
  return (
    <section className="panel traffic">
      <div className="flex items-center justify-between gap-3">
        <h2>{t("Action traffic")}</h2>
        <div className="range">
          {[1, 15, 60, 360].map((n, i) => (
            <button
              key={n}
              aria-pressed={range === n}
              onClick={() => setRange(n)}
            >
              {t(["1m", "15m", "1h", "6h"][i])}
            </button>
          ))}
        </div>
      </div>
      {waiting && (
        <p role="status">
          {t(failed ? "Totals unavailable" : "Updating totals…")}
        </p>
      )}
      <div className="stats">
        {stats.map((s) => (
          <div key={s.name}>
            <span>
              <s.icon size={15} color={s.color} />
              {t(s.name)}
            </span>
            <strong>{waiting ? "—" : digits(s.value)}</strong>
          </div>
        ))}
      </div>
      <div
        className="plot"
        role="img"
        dir="ltr"
        aria-label={t("Actions over time by status")}
        onMouseLeave={() => setHover(null)}
      >
        {[0, 1, 2, 3, 4].map((y) => (
          <div key={y} className="gridline" style={{ bottom: y * 25 + "%" }}>
            <span>{digits(tick * y)}</span>
          </div>
        ))}
        {!waiting && !total && (
          <div className="emptyPlot">{t("No actions in this window")}</div>
        )}
        {buckets.map((bucket, i) => (
          <div
            key={i}
            className="column"
            onMouseEnter={() => setHover(i)}
            onClick={() => setHover(i)}
          >
            {bucket.map((v, j) => (
              <div
                key={j}
                style={{
                  height: (100 * v) / (tick * 4) + "%",
                  background: tones[j],
                }}
              />
            ))}
          </div>
        ))}
        {hover !== null && (
          <div
            className="tooltip"
            style={{
              left:
                "clamp(0px," + ((100 * hover) / 60 - 10) + "%,100% - 135px)",
            }}
          >
            <b>{stamp(now - (60 - hover) * range * 1000)}</b>
            {buckets[hover].map((v, j) => (
              <div key={j}>
                {t(series[j])} <b>{digits(v)}</b>
              </div>
            ))}
          </div>
        )}
        <div className="axis">
          {[6, 5, 4, 3, 2, 1, 0].map((i) => (
            <span key={i}>
              {i
                ? range === 1
                  ? "−" + digits(i * 10) + (persian ? "ث" : "s")
                  : stamp(now - i * range * 10000)
                : live
                  ? stamp(now)
                  : t("Now")}
            </span>
          ))}
        </div>
      </div>
      <div className="legend">
        <strong>
          {t("Average requests/s")}{" "}
          <bdi>
            {waiting
              ? "—"
              : digits(
                  (total / (60 * range)).toLocaleString("en-US", {
                    maximumFractionDigits: 2,
                  }),
                )}
          </bdi>
        </strong>
        {series.map((s, i) => (
          <span key={s}>
            <i style={{ background: tones[i] }} />
            {t(s)}
          </span>
        ))}
      </div>
    </section>
  );
}
