import { useState } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  CheckCircle2,
  CircleAlert,
  CircleDollarSign,
  Fingerprint,
  LifeBuoy,
  ShieldCheck,
  ShieldAlert,
  ListChecks,
  WalletCards,
} from "lucide-react";
import { t, digits } from "./language";
import { money, type Scenario } from "./live";

const demos = [
  {
    id: "high_refund",
    title: "Review a refund",
    icon: ShieldCheck,
    text: "Check the amount against your approval policy.",
    amount: 150,
  },
  {
    id: "lost_response",
    title: "Recover a reply",
    icon: LifeBuoy,
    text: "Look up a lost response with the same key.",
    amount: 80,
  },
  {
    id: "unavailable",
    title: "Test a failure",
    icon: ShieldAlert,
    text: "Follow a service outage through limited retries.",
    amount: 80,
  },
] as const;

export function Sandbox({
  busy,
  run,
  all,
  threshold,
}: {
  busy: boolean;
  run: (s: Scenario) => void;
  all: () => void;
  threshold?: number;
}) {
  const [preview, setPreview] = useState(0);
  const selected = demos[preview];
  const needsReview = threshold !== undefined && selected.amount > threshold;
  const branch = needsReview ? 0 : preview === 2 ? 2 : 1;
  const paths = [
    { label: "Human review", icon: ListChecks },
    {
      label: preview === 1 ? "Saved response" : "Refund confirmed",
      icon: CheckCircle2,
    },
    { label: "Dead letter", icon: CircleAlert },
  ];
  return (
    <section className="launch">
      <div className="examples">
        <h2>{t("Choose a first scenario")}</h2>
        <p>{t("Use the simulator to explore a refund. No money moves.")}</p>
        <div className="choices" onMouseLeave={() => setPreview(0)}>
          {demos.map(({ id, title, icon: Icon, text, amount }, i) => (
            <button
              key={id}
              disabled={busy}
              onFocus={() => setPreview(i)}
              onMouseEnter={() => setPreview(i)}
              onClick={() => run(id)}
              data-preview={i === preview}
            >
              <Icon />
              <span>
                <strong>{t(title)}</strong>
                <small>{t(text)}</small>
              </span>
              <bdi>{money(amount)}</bdi>
              <ArrowUpRight />
            </button>
          ))}
        </div>
        <button className="link" onClick={all}>
          {t("See all scenarios")} <ArrowRight />
        </button>
      </div>
      <div className="blueprint" data-branch={branch}>
        <div className="bpTitle">
          <WalletCards /> {t("Refund preview")}
        </div>
        <div className="ticket">
          <CircleDollarSign />
          <span>
            {t("Signed request")}
            <strong>{money(selected.amount)}</strong>
          </span>
          <Fingerprint />
        </div>
        <div className="wire" />
        <div className="gate">
          <ShieldCheck />
          ActionGate
        </div>
        <div className="branches">
          <svg viewBox="0 0 300 48" preserveAspectRatio="none" aria-hidden>
            <path d="M150 0 V10 Q150 23 137 23 H63 Q50 23 50 36 V48" />
            <path d="M150 0 V48" />
            <path d="M150 0 V10 Q150 23 163 23 H237 Q250 23 250 36 V48" />
          </svg>
          {paths.map(({ label, icon: Icon }, i) => (
            <div key={label} className={i === branch ? "chosen" : ""}>
              <Icon />
              {t(label)}
            </div>
          ))}
        </div>
        <p>
          {threshold !== undefined ? (
            <>
              {t("Review above")} <bdi>{money(threshold)}</bdi>
            </>
          ) : (
            t("Policy check")
          )}{" "}
          <span dir="ltr">POST /api/refunds</span>
        </p>
      </div>
    </section>
  );
}

export function Workbench({
  limit,
  circuit,
  pending,
  open,
}: {
  limit?: number;
  circuit: string;
  pending: number;
  open: (value: "Policies" | "Circuits" | "Approvals") => void;
}) {
  return (
    <section className="workbench" aria-label={t("Gateway controls")}>
      <button onClick={() => open("Policies")}>
        <ShieldCheck />
        <span>
          {t("Review above")}
          <strong>{limit !== undefined ? money(limit) : "—"}</strong>
        </span>
        <ArrowUpRight />
      </button>
      <button onClick={() => open("Approvals")}>
        <ListChecks />
        <span>
          {t("Approval queue")}
          <strong>{digits(pending)}</strong>
        </span>
        <ArrowUpRight />
      </button>
      <button onClick={() => open("Circuits")} data-open={circuit !== "closed"}>
        <CircleDollarSign />
        <span>
          {t("Refund circuit")}
          <strong>
            {t(
              circuit === "closed"
                ? "Ready"
                : circuit === "open"
                  ? "Open"
                  : "Checking",
            )}
          </strong>
        </span>
        <ArrowUpRight />
      </button>
    </section>
  );
}
