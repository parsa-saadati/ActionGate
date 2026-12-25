"""Sample container usage for one disposable Compose project only."""

import json
import subprocess
import threading
import time
from contextlib import contextmanager


@contextmanager
def profile(compose):
    name = json.loads(
        compose("ps", "--format", "json", "gateway", capture=True).splitlines()[0]
    )
    if isinstance(name, list):
        name = name[0]
    prefix = name["Project"] + "-"
    stop = threading.Event()
    points = []

    def sample():
        while not stop.is_set():
            ids = subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "--filter",
                    "label=com.docker.compose.project=" + name["Project"],
                    "--format",
                    "{{.Names}}",
                ],
                text=True,
            ).split()
            if not ids:
                return
            proc = subprocess.run(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.Name}} {{.CPUPerc}} {{.MemUsage}}",
                    *ids,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            point = {}
            for line in proc.stdout.splitlines():
                container, cpu, mem, *_ = line.split()
                service = container.removeprefix(prefix).rsplit("-", 1)[0]
                if service == "gateway-run":
                    service = "client"
                if not cpu.endswith("%") or mem[-3:] not in ("KiB", "MiB", "GiB"):
                    continue
                values = point.setdefault(service, [0, 0])
                values[0] += float(cpu[:-1]) / 100
                values[1] += (
                    float(mem[:-3]) * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[mem[-3:]]
                )
            points.append((time.time(), point))
            stop.wait(1)

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    try:
        yield points
    finally:
        stop.set()
        thread.join(timeout=22)


def summary(points, start, seconds):
    series = [p for at, p in points if start + 2 <= at <= start + seconds]
    data = {}
    for service in sorted({s for p in series for s in p}):
        rows = [p[service] for p in series if service in p]
        data[service] = {
            "mean_cores": round(sum(v[0] for v in rows) / len(rows), 2),
            "peak_sample_mib": round(max(v[1] for v in rows), 1),
            "samples": len(rows),
        }
    return data
