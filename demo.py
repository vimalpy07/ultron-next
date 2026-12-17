"""A real loopback demonstration with a temporary identity, port and database."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import httpx
import uvicorn
from ultron_next.api import create_app
from ultron_next.config import Settings


def demo():
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        token = secrets.token_hex(32)
        cfg = Settings("sqlite:///" + Path(tmp, "demo.sqlite3").as_posix(), token, tick=0.2)
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_app(cfg), log_level="warning", proxy_headers=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if time.monotonic() > deadline or not worker.is_alive():
                    raise RuntimeError("Local demo server did not start.")
                time.sleep(0.05)
            with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + token},
                              trust_env=False, timeout=10) as client:
                profile = client.get("/v1/identity").raise_for_status().json()
                message = f"{profile['owner']}, ready to pick up the AI server idea we scheduled?"
                due = datetime.now(timezone.utc) + timedelta(seconds=3)
                client.post("/v1/reminders", json={"message": message, "request_id": "demo",
                            "due_at": due.isoformat()}).raise_for_status()
                print("Scheduled a sample follow-up. Listening for ULTRON...", flush=True)
                with client.stream("GET", "/v1/inbox/stream") as stream:
                    stream.raise_for_status()
                    for line in stream.iter_lines():
                        if line.startswith("data: "):
                            item = json.loads(line[6:])
                            assert item["message"] == message
                            print("ULTRON:", item["message"], flush=True)
                            break
                        if datetime.now(timezone.utc) > due + timedelta(seconds=6):
                            raise RuntimeError("No reminder arrived.")
                replay = client.get("/v1/inbox").raise_for_status().json()
                assert len(replay) == 1 and replay[0] == item
                assert client.get("/v1/inbox", params={"after": item["id"]}).json() == []
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("Server did not stop.")


if __name__ == "__main__":
    demo()
