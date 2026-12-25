"""Submit a JSON event from a file, or poll an existing receipt."""

import argparse
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import httpx

from python_sdk_client import ActionGate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--file", type=Path)
    mode.add_argument("--status", metavar="ACTION_ID")
    parser.add_argument("--key", help="Stable operation identifier for this event")
    args = parser.parse_args()
    target = os.environ["AG_WEBHOOK_URL"]
    if not target.startswith("https://"):
        parser.error("Configure a fixed HTTPS receiver in AG_WEBHOOK_URL")
    url = os.getenv("AG_URL", "http://127.0.0.1:18080")
    uid = uuid5(NAMESPACE_URL, "actiongate:webhook:" + target)
    with httpx.Client(base_url=url, timeout=30, trust_env=False) as http:
        agent = ActionGate(http, str(uid), os.environ["AG_WEBHOOK_KEY"])
        if args.status:
            receipt = agent.get(args.status)
        else:
            if not args.key:
                parser.error("--file requires --key")
            body = json.loads(args.file.read_text(encoding="utf-8"))
            if not isinstance(body, dict):
                parser.error("Event must be a JSON object")
            receipt = agent.execute(target, body, key=args.key)
        print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
