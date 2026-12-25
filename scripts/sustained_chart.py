"""Regenerate the README queue chart from the committed one-minute recording."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "docs" / "sustained"


def plot(run):
    end = run["final"]["seconds"]
    top = run["final"]["stored"]

    def x(t):
        return 84 + 778 * t / end

    def y(n):
        return 310 - 199 * n / top

    def curve(field):
        return " ".join(
            f"{x(p['seconds']):.1f},{y(p[field]):.1f}" for p in run["samples"]
        )

    stop = x(run["seconds"])
    grid = []
    for value in range(0, top, 10000):
        h = y(value)
        grid.append(f'<path d="M84 {h}H862" stroke="#29394e"/>')
        grid.append(f'<text x="70" y="{h + 5}" text-anchor="end">{value:,}</text>')
    for t in (0, 20, 40, 60, 80, 100):
        grid.append(f'<text x="{x(t)}" y="338" text-anchor="middle">{t}s</text>')
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="912" height="370" viewBox="0 0 912 370">
<title>How the queue drained after the signed load stopped</title>
<rect width="912" height="370" rx="16" fill="#101a29"/>
<g font-family="system-ui, sans-serif" font-size="15" fill="#b9c9de">
<text x="30" y="39" font-size="23" font-weight="700" fill="#ffffff">5,000 requests/s for 60 seconds</text>
<text x="30" y="69">{run["sent"]:,} sent  ·  {run["overload_503"]:,} returned HTTP 503</text>
<path d="M593 33h28" stroke="#75bcff" stroke-width="4"/>
<text x="633" y="39">Stored actions</text>
<path d="M593 63h28" stroke="#54e5bd" stroke-width="4"/>
<text x="633" y="69">Completed operations</text>
<rect x="{stop}" y="106" width="{862 - stop}" height="204" fill="#182739"/>
{"".join(grid)}
<path d="M{stop} 106V310" stroke="#a9bdd4" stroke-dasharray="4 5"/>
<text x="{stop - 10}" y="101" text-anchor="end" fill="#f3f6ff">Traffic stops</text>
<text x="862" y="98" text-anchor="end" fill="#54e5bd">{top:,} complete by {end:.1f}s</text>
<polyline points="{curve("stored")}" stroke="#75bcff" stroke-width="3.5" fill="none"/>
<polyline points="{curve("completed")}" stroke="#54e5bd" stroke-width="3.5" fill="none"/>
<text x="{stop + 16}" y="262" font-weight="600" fill="#f3f6ff">{run["window"]["backlog"]:,} unfinished at ~60s</text>
</g></svg>
"""


if __name__ == "__main__":
    data = json.loads((ROOT / "5000.json").read_text(encoding="utf-8"))
    (ROOT / "queue.svg").write_text(plot(data), encoding="utf-8")
