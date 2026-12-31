"""Plot two complete 5,000/s recordings using only their published counters."""

import argparse
import json
import math
from pathlib import Path

from scripts.stream_check import minutes


def series(record):
    if (record["rate"], record["seconds"]) != (5000, 1800):
        raise ValueError("Use the thirty-minute recordings")
    rows = list(minutes(record))
    gap = [r["cumulative_writes_minus_stored"] + r["backlog_at_end"] for r in rows]
    peak = [r["peak_committed_backlog"] for r in rows]
    return gap, peak


def chart(first, second):
    a, b = series(first), series(second)
    svg = [
        (
            '<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="610" '
            'viewBox="0 0 1080 610" role="img" aria-labelledby="title desc">'
        ),
        '<title id="title">Thirty minutes at 5,000 signed requests per second</title>',
        (
            f'<desc id="desc">At cutoff the gap between writes and committed successes '
            f"was {a[0][-1]:,} in the coupled run and {b[0][-1]:,} with split delivery. "
            "The lower panel shows the peak admitted backlog sampled each second.</desc>"
        ),
        '<rect width="1080" height="610" rx="14" fill="#101c2b"/>',
        '<g font-family="Segoe UI,Arial,sans-serif" font-size="15" fill="#e9f0fa">',
        (
            '<text x="30" y="40" font-size="24" font-weight="bold">'
            "5,000 signed requests/s  ·  30 minutes</text>"
        ),
    ]
    colors = ("#ffaf75", "#59deca")
    for x, label, color in zip(
        (596, 822), ("Coupled", "Split delivery"), colors, strict=True
    ):
        svg.extend(
            [
                f'<circle cx="{x}" cy="33" r="6" fill="{color}"/>',
                f'<text x="{x + 15}" y="39" font-size="18">{label}</text>',
            ]
        )
    for i, (name, description) in enumerate(
        (
            (
                "Cumulative writes minus committed successes",
                "Includes rejected requests, uncommitted writes and unfinished actions.",
            ),
            (
                "Peak committed backlog per minute",
                "Largest number of admitted actions without a committed success at a one-second boundary.",
            ),
        )
    ):
        bottom = 247 + 258 * i
        step = 10000 if not i else 1000
        ceiling = max(1, math.ceil(max(*a[i], *b[i]) / (2 * step))) * 2 * step
        svg.extend(
            [
                (
                    f'<text x="30" y="{bottom - 163}" font-size="19" '
                    f'font-weight="bold">{name}</text>'
                ),
                f'<text x="30" y="{bottom - 140}" fill="#c1ccdc">{description}</text>',
            ]
        )
        for tick in (0, 1, 2):
            y = bottom - 59 * tick
            svg.append(
                f'<path d="M90 {y}H1020" stroke="#415065"/>'
                f'<text x="79" y="{y + 5}" text-anchor="end" fill="#c1ccdc">'
                f"{ceiling * tick // 2:,}</text>"
            )
        for tick in (1, 5, 10, 15, 20, 25, 30):
            x = 105 + (tick - 1) * 31
            svg.append(
                f'<text x="{x}" y="{bottom + 23}" text-anchor="middle" '
                f'fill="#c1ccdc">{tick}</text>'
            )
        for line, color in zip((a[i], b[i]), colors, strict=True):
            points = [
                (105 + j * 31, round(bottom - value * 118 / ceiling, 2))
                for j, value in enumerate(line)
            ]
            coords = " ".join(f"{x},{y}" for x, y in points)
            svg.append(
                f'<polyline points="{coords}" fill="none" stroke="{color}" '
                'stroke-width="3" stroke-linejoin="round"/>'
            )
            for j, (x, y) in enumerate(points):
                svg.append(
                    f'<circle cx="{x}" cy="{y}" r="3.5" fill="{color}">'
                    f"<title>Minute {j + 1} · {line[j]:,}</title></circle>"
                )
    svg.append(
        '<text x="540" y="558" text-anchor="middle" fill="#c1ccdc">Minute</text>'
        f'<text x="30" y="591" font-size="17">At cutoff, writes minus successes'
        f'  ·  <tspan fill="{colors[0]}">Coupled {a[0][-1]:,}</tspan>'
        f'  ·  <tspan fill="{colors[1]}">Split delivery {b[0][-1]:,}</tspan></text>'
        "</g></svg>"
    )
    return "\n".join(svg) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("first", type=Path)
    p.add_argument("second", type=Path)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    reports = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (args.first, args.second)
    ]
    args.out.write_text(chart(*reports), encoding="utf-8", newline="\n")
