"""Local single-user server and a small terminal client."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from uuid import uuid4

import httpx
import uvicorn


def main():
    parser = argparse.ArgumentParser(prog="python -m ultron_next")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "health", "identity", "inbox", "pause", "resume"):
        sub.add_parser(name)
    watch = sub.add_parser("listen")
    watch.add_argument("--after", type=int, default=0)
    add = sub.add_parser("remind")
    add.add_argument("seconds", type=int)
    add.add_argument("message")
    cancel = sub.add_parser("cancel")
    cancel.add_argument("id")
    ask = sub.add_parser("ask")
    ask.add_argument("provider", choices=("ollama", "gemini"))
    ask.add_argument("message")
    args = parser.parse_args()
    token = os.environ.get("NEXT_TOKEN")
    if not token:
        parser.error("Set NEXT_TOKEN in this terminal first.")
    if args.command == "serve":
        from .api import create_app
        uvicorn.run(create_app(), host="127.0.0.1", port=8765, access_log=False, proxy_headers=False)
        return
    with httpx.Client(base_url="http://127.0.0.1:8765", headers={"Authorization": "Bearer " + token},
                      trust_env=False, timeout=50) as client:
        if args.command == "listen":
            with client.stream("GET", "/v1/inbox/stream", params={"after": args.after}, timeout=None) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    if line.startswith("data: "):
                        event = json.loads(line[6:])
                        print(f'[{event["id"]}] ULTRON: {event["message"]}', flush=True)
            return
        if args.command == "remind":
            due = datetime.now(timezone.utc) + timedelta(seconds=args.seconds)
            response = client.post("/v1/reminders", json={"message": args.message,
                                   "due_at": due.isoformat(), "request_id": uuid4().hex})
        elif args.command == "cancel":
            response = client.post(f"/v1/reminders/{args.id}/cancel")
        elif args.command in {"pause", "resume"}:
            response = client.put("/v1/scheduler", json={"paused": args.command == "pause"})
        elif args.command == "ask":
            response = client.post("/v1/ask", json={"provider": args.provider, "prompt": args.message})
        else:
            response = client.get("/health" if args.command == "health" else "/v1/" + args.command)
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        response.raise_for_status()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except httpx.HTTPError:
        raise SystemExit("Request failed. Check local server status and configuration.") from None
