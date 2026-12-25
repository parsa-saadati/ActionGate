import { t, digits, persian } from "./language";
import { useState } from "react";
import { Activity, CheckCircle2, Hourglass, TriangleAlert } from "lucide-react";
import { stamp, type Action } from "./live";

const series = ["Succeeded", "Rejected", "Failed", "Other"];
const tones = ["#4fd4b4", "#ad9bfc", "#ff827d", "#e9bb62"];
export function Traffic({ rows, now }: { rows: Action[]; now: number }) {
  const [range, setRange] = useState(1);
  const [hover, setHover] = useState<number | null>(null);
  const buckets = Array.from({ length: 60 }, () => [0, 0, 0, 0]);
  let success = 0,
    failures = 0,
    total = 0;
  for (const a of rows) {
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
  const peak = Math.max(1, ...buckets.map((b) => b.reduce((x, y) => x + y, 0)));
  const tick = Math.ceil(peak / 4);
  const stats = [
    {
      name: "Total actions",
      value: total.toLocaleString("en-US"),
      icon: Activity,
      color: "#a8b7ce",
    },
    {
      name: "Success rate",
      value: (total ? (100 * success) / total : 0).toFixed(1) + "%",
      icon: CheckCircle2,
      color: tones[0],
    },
    {
      name: "Awaiting approval",
      value: rows.filter(
        (a) => a.status === "awaiting_approval" && now - a.time < range * 60000,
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
      <div className="stats">
        {stats.map((s) => (
          <div key={s.name}>
            <span>
              <s.icon size={15} color={s.color} />
              {t(s.name)}
            </span>
            <strong>{digits(s.value)}</strong>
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
        {!total && (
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
                : t("Now")}
            </span>
          ))}
        </div>
      </div>
      <div className="legend">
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
