"""A stand-in for the sign-in Chrome: the profile lock and just enough of the
DevTools protocol, over the pipe on fds 3 and 4, for cdp.py.

Behaviour comes from the environment, so a test can shape it:
    FAKE_CHROME_DELAY         seconds before the lock appears (a cold start)
    FAKE_CHROME_TOKEN_FILE    the page's token is read from here on every evaluate
    FAKE_CHROME_IGNORE_CLOSE  set: Browser.close is answered but ignored
    FAKE_CHROME_LOG           commands received are appended here, one per line

Like Chrome it exits, removing its lock, on Browser.close, on SIGTERM and
when the other end of the pipe goes away.
"""

import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

PROFILE = Path(next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--user-data-dir=")))
LOCK = PROFILE / "SingletonLock"
TOKEN_FILE = os.environ.get("FAKE_CHROME_TOKEN_FILE", "")
LOG = os.environ.get("FAKE_CHROME_LOG", "")
TARGETS = [
    {"targetId": "T0", "type": "page", "url": "https://example.org/?u=https://music.apple.com/"},
    {"targetId": "T1", "type": "page", "url": "https://music.apple.com/us/new"},
]


def log(line: str) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def leave(*_args) -> None:
    try:
        LOCK.unlink()
    except OSError:
        pass
    os._exit(0)


def page_token() -> str:
    try:
        return Path(TOKEN_FILE).read_text("utf-8").strip()
    except OSError:
        return ""


def send(payload: dict) -> None:
    os.write(4, json.dumps(payload).encode() + b"\0")


def answer(message: dict) -> None:
    method, params = message.get("method"), message.get("params") or {}
    log(f"{method} {message.get('sessionId') or 'browser'}")
    result: dict = {}
    if method == "Target.getTargets":
        result = {"targetInfos": TARGETS}
    elif method == "Target.attachToTarget":
        send({"method": "Target.attachedToTarget", "params": {}})  # an event comes first
        result = {"sessionId": "S-" + params["targetId"]}
    elif method == "Runtime.evaluate":
        result = {"result": {"type": "string",
                             "value": page_token() if message.get("sessionId") == "S-T1" else "WRONG PAGE"}}
    send({"id": message["id"], "result": result})
    if method == "Browser.close" and not os.environ.get("FAKE_CHROME_IGNORE_CLOSE"):
        threading.Timer(0.05, leave).start()


def main() -> None:
    signal.signal(signal.SIGTERM, leave)
    if "--remote-debugging-pipe" not in sys.argv or any("debugging-port" in a for a in sys.argv):
        sys.exit("started without the DevTools pipe")
    time.sleep(float(os.environ.get("FAKE_CHROME_DELAY") or 0))
    PROFILE.mkdir(parents=True, exist_ok=True)
    try:
        LOCK.unlink()
    except OSError:
        pass
    os.symlink(f"{socket.gethostname()}-{os.getpid()}", LOCK)
    log("started")
    buffer = b""
    while chunk := os.read(3, 65536):
        *messages, buffer = (buffer + chunk).split(b"\0")
        for data in messages:
            answer(json.loads(data))
    log("pipe closed")
    leave()


if __name__ == "__main__":
    main()
