"""Signed generator calibration, with no external network or product endpoints."""

import argparse
import asyncio
import json
import multiprocessing
import os
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from scripts.load_driver import drive


async def reply(reader, writer):
    try:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            length = int(head.split(b"Content-Length: ")[1].split(b"\r")[0])
            await reader.readexactly(length)
            body = b'{"action_id":"' + str(uuid4()).encode() + b'","status":"queued"}'
            writer.write(
                b"HTTP/1.1 202 Accepted\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
    except (EOFError, OSError):
        pass
    finally:
        writer.close()


def responder(pipe):
    import uvloop

    async def serve():
        async with await asyncio.start_server(
            reply, "127.0.0.1", 0, backlog=1024
        ) as server:
            pipe.send(server.sockets[0].getsockname()[1])
            await server.serve_forever()

    uvloop.run(serve())


async def calibrate(args, port):
    result = []
    secret = os.urandom(32)
    for i in range(args.repeats):
        for rate in (
            args.rates[i % len(args.rates) :] + args.rates[: i % len(args.rates)]
        ):
            with tempfile.TemporaryFile() as spool:
                run = await drive(
                    rate, args.seconds, args.connections, secret, spool, probe_port=port
                )
            del run["start_clock"]
            run.update(
                rate=rate,
                seconds=args.seconds,
                connections=args.connections,
                clean=run["scheduled"] == run["http"].get(202, 0)
                and run["written_late"] == 0
                and run["scheduler_lag_ms"]["p99"] <= 100,
            )
            result.append(run)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rates", nargs="+", type=int, default=[6000, 8000, 10000])
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--connections", type=int, default=512)
    parser.add_argument("--out", type=Path, default=Path("probe.json"))
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (
        1 <= args.repeats <= 10
        and 1 <= args.seconds <= 180
        and 1 <= args.connections <= 8192
        and all(1 <= r <= 30000 for r in args.rates)
    ):
        parser.error("Check probe duration, repetitions, connections and rate")
    if args.inside:
        import uvloop

        receive, send = multiprocessing.Pipe(duplex=False)
        server = multiprocessing.Process(target=responder, args=(send,), daemon=True)
        server.start()
        try:
            if not receive.poll(10):
                raise TimeoutError("Loopback responder unavailable")
            print(json.dumps(uvloop.run(calibrate(args, receive.recv()))))
        finally:
            server.terminate()
            server.join()
        return
    root = Path(__file__).resolve().parents[1]
    image = subprocess.check_output(
        ["docker", "build", "-q", "./gateway"], cwd=root, text=True
    ).strip()
    raw = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--volume",
            "/tmp",
            "--volume",
            f"{root / 'scripts'}:/app/scripts:ro",
            image,
            "python",
            "-m",
            "scripts.probe",
            "--inside",
            "--rates",
            *map(str, args.rates),
            "--seconds",
            str(args.seconds),
            "--connections",
            str(args.connections),
            "--repeats",
            str(args.repeats),
        ],
        text=True,
    )
    records = json.loads(raw)
    args.out.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    for run in records:
        print(
            run["rate"],
            run["clean"],
            run["missed"],
            run["written_late"],
            run["scheduler_lag_ms"],
        )


if __name__ == "__main__":
    main()
