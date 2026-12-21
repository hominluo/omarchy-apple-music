"""A very small Chrome DevTools Protocol client, standard library only.

The sign-in window is the one place where the daemon needs to know what the
page thinks, rather than what Chrome has already flushed to disk: a fresh
session's ``media-user-token`` cookie can sit in memory for half a minute
before the cookie database sees it, and the web player itself knows the token
the moment the user finishes signing in.

Only what is needed is implemented: start the browser with a private pipe to
it, find the page, evaluate one expression, and close the browser once
sign-in is over.

DevTools has no authentication, and a TCP listener on loopback is open to
every account on the machine. So there is none: Chrome is started with
``--remote-debugging-pipe`` and talks over two pipes it inherits. No other
process can connect to them. Chrome also quits when its end of the pipe
closes, so a daemon that dies takes the sign-in window with it.
"""

import fcntl
import json
import os
import select
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

# A reply is a token or a list of tabs; more than this is not an answer.
MAX_MESSAGE = 4 << 20
PAGE_HOST = "music.apple.com"

# Chrome reads commands on fd 3 and writes replies on fd 4. bash puts them
# there (Python's preexec_fn is not safe in a process with threads) and then
# becomes the browser, so the pid is the browser's own.
_ON_3_AND_4 = 'r=$1 w=$2; shift 2; exec 3<&"$r" 4>&"$w" {r}<&- {w}>&-; exec "$@"'


class CdpError(Exception):
    pass


def browser_pid(profile: Path) -> int | None:
    """The pid of the Chrome holding `profile` open, from its SingletonLock.

    The lock is a symlink to "hostname-pid". Another host's pid (a home
    directory shared over the network) means nothing here, so it is not one.
    """
    try:
        target = os.readlink(profile / "SingletonLock")
    except OSError:
        return None
    host, _, pid = target.rpartition("-")
    if host and host != socket.gethostname():
        return None
    try:
        pid_number = int(pid)
        os.kill(pid_number, 0)
    except (ValueError, OSError):
        return None
    return pid_number


def _above_stdio(fd: int) -> int:
    """The same pipe end on a number bash's redirections cannot clobber."""
    try:
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    finally:
        os.close(fd)


class Pipe:
    """Our end of a browser's DevTools pipe: JSON messages, NUL-terminated."""

    def __init__(self, read_fd: int, write_fd: int):
        self._read_fd = read_fd
        self._write_fd = write_fd
        self._buffer = b""
        self._next_id = 0
        self._closed = False
        self._lock = threading.Lock()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)

    def call(self, method: str, params: dict | None = None, session: str = "",
             timeout: float = 3.0) -> dict:
        """Send one command and return its result."""
        with self._lock:
            if self._closed:
                raise CdpError("the pipe is closed")
            deadline = time.monotonic() + timeout
            self._next_id += 1
            message = {"id": self._next_id, "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
            self._send(json.dumps(message).encode() + b"\0", deadline)
            while True:
                reply = self._receive(deadline)
                # Events, and answers to a call that timed out, are skipped.
                if reply.get("id") != message["id"]:
                    continue
                if reply.get("error"):
                    raise CdpError(str(reply["error"].get("message", "refused")))
                return reply.get("result") or {}

    def _wait(self, fd: int, event: int, deadline: float) -> None:
        poller = select.poll()
        poller.register(fd, event)
        if not poller.poll(max(0, int((deadline - time.monotonic()) * 1000))):
            raise CdpError("no answer from the browser")

    def _send(self, data: bytes, deadline: float) -> None:
        sent = 0
        while sent < len(data):
            self._wait(self._write_fd, select.POLLOUT, deadline)
            try:
                sent += os.write(self._write_fd, data[sent:])
            except BlockingIOError:
                continue
            except OSError as error:
                raise CdpError(str(error)) from error

    def _receive(self, deadline: float) -> dict:
        while b"\0" not in self._buffer:
            if len(self._buffer) > MAX_MESSAGE:
                self._shut()
                raise CdpError("the browser's answer is too large")
            self._wait(self._read_fd, select.POLLIN, deadline)
            try:
                chunk = os.read(self._read_fd, 65536)
            except BlockingIOError:
                continue
            except OSError as error:
                raise CdpError(str(error)) from error
            if not chunk:
                raise CdpError("the browser closed the pipe")
            self._buffer += chunk
        data, _, self._buffer = self._buffer.partition(b"\0")
        try:
            reply = json.loads(data.decode("utf-8", "replace"), strict=False)
        except ValueError as error:
            raise CdpError("a torn reply") from error
        return reply if isinstance(reply, dict) else {}

    def _shut(self) -> None:
        if not self._closed:
            self._closed = True
            os.close(self._read_fd)
            os.close(self._write_fd)

    def close(self) -> None:
        with self._lock:
            self._shut()


def launch(command: list[str], env: dict | None = None) -> tuple[subprocess.Popen, Pipe]:
    """Start a browser with a DevTools pipe that only this process holds."""
    fds: list[int] = []
    try:
        for end in (*os.pipe(), *os.pipe()):
            fds.append(end)
        for index, fd in enumerate(fds):
            fds[index] = -1
            fds[index] = _above_stdio(fd)
        commands_r, commands_w, replies_r, replies_w = fds
        proc = subprocess.Popen(
            ["bash", "-p", "-c", _ON_3_AND_4, "bash", str(commands_r), str(replies_w),
             command[0], "--remote-debugging-pipe", *command[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(commands_r, replies_w),
            start_new_session=True,
            env=env,
        )
    except BaseException:
        for fd in fds:
            if fd >= 0:
                os.close(fd)
        raise
    os.close(commands_r)
    os.close(replies_w)
    return proc, Pipe(replies_r, commands_w)


def _is_player(target: dict) -> bool:
    url = urlsplit(str(target.get("url") or ""))
    return target.get("type") == "page" and url.scheme == "https" and url.hostname == PAGE_HOST


def evaluate(pipe: Pipe, expression: str):
    """Evaluate one expression in the Apple Music page and return its value."""
    targets = pipe.call("Target.getTargets").get("targetInfos") or []
    page = next((t for t in targets if _is_player(t)), None)
    if page is None:
        raise CdpError("no Apple Music page")
    session = str(pipe.call("Target.attachToTarget",
                            {"targetId": page.get("targetId"), "flatten": True}).get("sessionId") or "")
    if not session:
        raise CdpError("could not attach to the page")
    try:
        result = pipe.call("Runtime.evaluate",
                           {"expression": expression, "returnByValue": True, "awaitPromise": True},
                           session=session)
    finally:
        try:
            pipe.call("Target.detachFromTarget", {"sessionId": session})
        except CdpError:
            pass
    if result.get("exceptionDetails"):
        raise CdpError(str(result["exceptionDetails"].get("text", "exception")))
    return (result.get("result") or {}).get("value")


TOKEN_EXPRESSION = """(() => {
  const mk = (window.MusicKit && window.MusicKit.getInstance) ? window.MusicKit.getInstance() : null;
  if (mk && mk.musicUserToken) return mk.musicUserToken;
  if (mk && !mk.isAuthorized) return "";
  for (let i = 0; i < localStorage.length; i++) {
    const value = localStorage.getItem(localStorage.key(i));
    if (value && /^[A-Za-z0-9%._-]{200,}$/.test(value) && (value.includes('%') || value.length > 400)) return value;
  }
  return "";
})()"""


def close_browser(pipe: Pipe) -> None:
    """Ask the browser to quit, the way its own menu does.

    Browser.close is a clean shutdown: cookies are flushed and the profile
    lock is released. Chrome may drop the pipe before it answers, and that
    is an answer too.
    """
    try:
        pipe.call("Browser.close")
    except CdpError:
        pass


def page_token(pipe: Pipe) -> str | None:
    """The token the signed-in page holds, when the window is still open."""
    try:
        value = evaluate(pipe, TOKEN_EXPRESSION)
    except CdpError:
        return None
    return str(value) if value else None
