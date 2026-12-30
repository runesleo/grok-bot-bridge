#!/usr/bin/env python3
"""Grok Bot Bridge: let Claude Code / any script hand tasks to your Grok Bots, once, and get the answers back.

  setup    Create ~/.grok-bridge/bots.env (mode 600) when it is missing.
           Prints READY or NEED_WEBHOOK. Never prints the webhook URL or key.
  send     POST {job_id, task} to a Bot's webhook routine. Each job_id goes out at most once;
           a timeout is recorded as UNKNOWN and never retried automatically.
           --url and --key supply the pair and skip the config file.
  harvest  Read the Grok Bot desktop app's local chat copies (macOS) for replies that start
           with `BRIDGE_RESULT <job_id>`, save each to results/<job_id>.md, mark it REPLIED.
  status   Show the latest ledger row for a job.
  list     Show the latest row for every job in first-seen order.
  mcp      Stdio MCP for the Claude Code plugin. Uses BRIDGE_PLUGIN_URL and BRIDGE_PLUGIN_KEY
           from the environment. Does not read the config file.

Running this file yourself: ~/.grok-bridge/bots.env, one pair per Bot (chmod 600):
  BRIDGE_URL_RESEARCH=https://...      BRIDGE_KEY_RESEARCH=...
Set GROK_BRIDGE_HOME to move the config, ledger, and results together.
The Claude Code plugin does not read that file. Claude Code asks for bridge_url and bridge_key.
Standard library only. Python 3.9+.
"""
from __future__ import annotations

import argparse, base64, glob, json, os, re, sys, time, urllib.request
import errno
import stat
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

HOME = Path(os.environ.get("GROK_BRIDGE_HOME") or Path.home() / ".grok-bridge")
ENV, LEDGER, RESULTS = HOME / "bots.env", HOME / "sent.jsonl", HOME / "results"
APP_STORE = Path.home() / "Library/Application Support/Grok Bot/sand-client-persistence"
RESULT_RE = re.compile(r"BRIDGE_RESULT\s+(\S+)\s*$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")  # also a safe file name
PLUGIN_VERSION = "0.3.0"
PLUGIN_BOT = "INBOX"


_CONFIG_STUB = (
    "# Local config for grok-bot-bridge. One pair per Bot.\n"
    "# Edit this file on your machine. Do not commit it. Do not paste the key into chat.\n"
    "# BRIDGE_URL_RESEARCH=\n"
    "# BRIDGE_KEY_RESEARCH=\n"
)


def load_env(path=None) -> dict:
    if path is None:
        path = ENV
    if not path.exists():
        raise SystemExit(
            "no config: run `grok_bridge.py setup`, then fill BRIDGE_URL_<NAME> and "
            "BRIDGE_KEY_<NAME> in ~/.grok-bridge/bots.env (or bots.env under GROK_BRIDGE_HOME). "
            "Do not paste the key into chat."
        )
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def bot_names(env: dict) -> list[str]:
    """Bot names that have both an https URL and a key. The values are not returned."""
    found = []
    for key, url in env.items():
        if not key.startswith("BRIDGE_URL_"):
            continue
        name = key[len("BRIDGE_URL_"):]
        if name and isinstance(url, str) and url.startswith("https://") and env.get(f"BRIDGE_KEY_{name}"):
            found.append(name)
    return sorted(found)


def ensure_local_config(home: Path | None = None) -> dict:
    """Create bots.env (mode 600) when missing. Status only: never the URL or the key."""
    home = HOME if home is None else Path(home)
    env_path = home / "bots.env"
    created = False
    if not env_path.exists():
        made_dir = not home.exists()
        home.mkdir(parents=True, exist_ok=True)
        if made_dir:
            os.chmod(home, 0o700)
        try:
            fd = os.open(env_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.write(fd, _CONFIG_STUB.encode())
            finally:
                os.close(fd)
            os.chmod(env_path, 0o600)
            created = True
    env = load_env(env_path) if env_path.is_file() else {}
    names = bot_names(env)
    return {"status": "READY" if names else "NEED_WEBHOOK", "created": created, "bots": names}


def _invalid_constant(value):
    raise ValueError("invalid JSON constant")


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _ambiguous_http(code):
    return isinstance(code, int) and (300 <= code < 400 or code == 408 or 500 <= code < 600)


def _ledger_row(line):
    row = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant,
                     object_pairs_hook=_unique_object)
    if (not isinstance(row, dict) or not isinstance(row.get("job_id"), str)
            or not JOB_ID_RE.fullmatch(row["job_id"])
            or row.get("status") not in ("SENT", "UNKNOWN", "REPLIED", "PENDING", "FAILED")):
        raise ValueError("invalid ledger row")
    code = row.get("http")
    if row["status"] == "FAILED" and isinstance(code, int) and 200 <= code < 300:
        raise ValueError("successful HTTP status on failed job")
    # Check nested values and keys for overflowing floats and unpaired surrogates.
    json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return row


def _sync_directory(path):
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise


class Ledger:
    """A snapshot of readable rows and any problems with the file."""

    def __init__(self, path):
        self.path = path
        self.rows = []
        self.blocked = set()
        self.replied = set()
        self.damaged_lines = []
        self.needs_dir_sync = False
        self.unterminated = False
        self.error = None
        try:
            self._read()
        except OSError:
            self.error = {"status": "LEDGER_UNREADABLE"}

    def _read(self):
        try:
            info = self.path.stat()
        except FileNotFoundError:
            if self.path.is_symlink():
                raise
            self.needs_dir_sync = True
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            self.error = {"status": "LEDGER_UNREADABLE"}
            return
        pending = set()
        with self.path.open("rb") as stream:
            for number, line in enumerate(stream, 1):
                self.unterminated = not line.endswith(b"\n")
                if not line.strip() and not self.unterminated:
                    continue
                try:
                    row = _ledger_row(line)
                except (ValueError, RecursionError):
                    self.damaged_lines.append(number)
                    continue
                self.rows.append(row)
                job, status = row["job_id"], row["status"]
                if status == "PENDING":
                    pending.add(job)
                else:
                    pending.discard(job)
                    if status != "FAILED" or _ambiguous_http(row.get("http")):
                        self.blocked.add(job)
                    if status == "REPLIED":
                        self.replied.add(job)
        self.blocked.update(pending)
        if self.damaged_lines:
            self.error = {"status": "LEDGER_DAMAGED", "damaged_lines": self.damaged_lines,
                          "unterminated": self.unterminated}

    @contextmanager
    def writer(self):
        # Open before posting or saving a result so access failures stop the operation.
        try:
            stream = self.path.open("a", encoding="utf-8")
        except OSError:
            raise LedgerError({"status": "LEDGER_UNREADABLE"}) from None
        try:
            yield stream
        finally:
            try:
                stream.close()
            except OSError:
                raise LedgerError({"status": "LEDGER_WRITE_FAILED"}) from None

    def append(self, stream, row):
        prefix = "\n" if self.unterminated else ""
        try:
            stream.write(prefix + json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            if self.needs_dir_sync:
                _sync_directory(self.path.parent)
                self.needs_dir_sync = False
        except (OSError, ValueError):
            raise LedgerError({"status": "LEDGER_WRITE_FAILED"}) from None
        self.unterminated = False


def rows(ledger=LEDGER) -> list[dict]:
    return Ledger(ledger).rows


class LedgerError(Exception):
    def __init__(self, details):
        self.details = details
        super().__init__(details["status"])


def _open_lock(path):
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    lock = path.parent / "sent.lock"
    try:
        mode = lock.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise OSError("invalid lock")
    try:
        return os.open(lock, os.O_RDWR | os.O_CREAT | flags, 0o600)
    except OSError:
        return None


@contextmanager
def _locked_ledger(path, job_id=None):
    fd = None
    try:
        try:
            if path.is_symlink() and not path.exists():
                raise OSError("broken ledger link")
            path = Path(os.path.realpath(path))
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = _open_lock(path)
            if fd is not None:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("invalid lock")
                elif fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                elif msvcrt is not None:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                else:
                    raise OSError("no locking support")
        except OSError:
            raise LedgerError({"status": "LEDGER_UNREADABLE"}) from None
        ledger = Ledger(path)
        if ledger.error:
            raise LedgerError(ledger.error)
        if fd is None:
            # Without sent.lock only a read-only no-op is safe.
            if job_id is None:
                needs_lock = bool(ledger.blocked - ledger.replied)
            else:
                needs_lock = job_id not in ledger.blocked
            if needs_lock:
                raise LedgerError({"status": "LEDGER_UNREADABLE"})
        yield ledger
    finally:
        if fd is not None:
            os.close(fd)


def ledger_status(job_id=None):
    if job_id is not None and not JOB_ID_RE.fullmatch(job_id):
        return {"job_id": job_id, "status": "BAD_JOB_ID"}, 1
    ledger = Ledger(LEDGER)
    latest = {row["job_id"]: row for row in ledger.rows}
    error = ledger.error
    if job_id is None:
        jobs = list(latest.values())
        return (dict(error, jobs=jobs), 2) if error else (jobs, 0)
    if error:
        if job_id in latest:
            error["last"] = latest[job_id]
        return dict(error, job_id=job_id), 2
    if job_id in latest:
        return latest[job_id], 0
    return {"job_id": job_id, "status": "NOT_FOUND"}, 1


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(url, key, body, timeout=30) -> int:
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {key}", "content-type": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=timeout) as r:
        return r.status


def send(bot, job_id, task, *, ledger=None, env=None, poster=None) -> dict:
    if ledger is None:
        ledger = LEDGER
    if poster is None:
        poster = post
    if not JOB_ID_RE.fullmatch(job_id):
        return {"job_id": job_id, "status": "BAD_JOB_ID"}
    try:
        with _locked_ledger(ledger, job_id) as snapshot:
            return _send_locked(snapshot, bot, job_id, task, env, poster)
    except LedgerError as exc:
        return dict(exc.details, job_id=job_id)


def _send_locked(snapshot, bot, job_id, task, env, poster):
    if job_id in snapshot.blocked:
        return {"job_id": job_id, "status": "ALREADY_SENT"}
    env = env if env is not None else load_env()
    url, key = env.get(f"BRIDGE_URL_{bot.upper()}"), env.get(f"BRIDGE_KEY_{bot.upper()}")
    if not (url and key):
        return {"job_id": job_id, "status": "NO_WEBHOOK"}
    if not url.startswith("https://"):
        return {"job_id": job_id, "status": "NOT_HTTPS"}  # never send the key in clear text
    with snapshot.writer() as stream:
        snapshot.append(stream, {"ts": int(time.time()), "job_id": job_id, "bot": bot, "status": "PENDING"})
        try:
            code = poster(url, key, {"job_id": job_id, "task": task})
        except Exception as exc:
            code = getattr(exc, "code", None)
        if not isinstance(code, int):
            code = None
        if code is None or _ambiguous_http(code):
            st = "UNKNOWN"
        else:
            st = "SENT" if 200 <= code < 300 else "FAILED"
        snapshot.append(stream, {"ts": int(time.time()), "job_id": job_id, "bot": bot, "http": code, "status": st})
    return {"job_id": job_id, "status": st, "http": code}


def _slice_name(path: str) -> str:
    n = os.path.basename(path)[:-5]
    try:
        return base64.b32decode(n.upper() + "=" * (-len(n) % 8)).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def _objects(raw: str):
    """The app's .blob files hold JSON message objects behind a binary header; brace-match them out."""
    for m in re.finditer(r'\{"kind"\s*:\s*"send-message"', raw):
        depth, i, in_str, esc = 0, m.start(), False, False
        while i < len(raw):
            c = raw[i]
            if in_str:
                esc, in_str = (False, in_str) if esc else (c == "\\", c != '"')
            elif c == '"':
                in_str = True
            elif c in "{}":
                depth += 1 if c == "{" else -1
                if depth == 0:
                    break
            i += 1
        try:
            yield json.loads(raw[m.start(): i + 1])
        except ValueError:
            continue


def local_replies(store=APP_STORE) -> list[dict]:
    """Assistant messages from every Grok Bot chat saved on this Mac. Read-only."""
    out = []
    for f in glob.glob(str(store / "*.blob")):
        if "transcript.replicas" not in _slice_name(f):
            continue
        raw = open(f, "rb").read().decode("utf-8", "replace")
        for obj in _objects(raw):
            body = (obj.get("message") or {}).get("content")
            if isinstance(body, str) and body.strip():
                out.append({"content": body, "ts": obj.get("timestampMs") or 0})
    return sorted(out, key=lambda r: r["ts"])


def harvest(*, ledger=LEDGER, results=RESULTS, reader=local_replies) -> list[str]:
    with _locked_ledger(ledger) as snapshot:
        return _harvest_locked(snapshot, results, reader)


def _harvest_locked(snapshot, results, reader):
    waiting = snapshot.blocked - snapshot.replied
    got = []
    for msg in (reader() if waiting else []):
        text = msg["content"].strip()
        m = RESULT_RE.match(text.splitlines()[0].strip())
        if not m or not JOB_ID_RE.fullmatch(m.group(1)) or m.group(1) not in waiting:
            continue
        job_id = m.group(1)
        waiting.discard(job_id)
        with snapshot.writer() as stream:
            results.mkdir(parents=True, exist_ok=True)
            out = results / f"{job_id}.md"
            out.write_text(text + "\n", encoding="utf-8")
            snapshot.append(stream, {"ts": int(time.time()), "job_id": job_id, "status": "REPLIED", "result": f"{job_id}.md"})
        got.append(job_id)
    return got


def _present(value: str | None) -> str:
    text = (value or "").strip()
    if not text or "${" in text:
        return ""
    return text


def send_configured(url, key, job_id, task, *, ledger=None, poster=None) -> dict:
    """Send one explicit pair. Never reads the config file."""
    url, key = _present(url), _present(key)
    env = {f"BRIDGE_URL_{PLUGIN_BOT}": url, f"BRIDGE_KEY_{PLUGIN_BOT}": key}
    return send(PLUGIN_BOT, job_id, task, ledger=ledger, env=env, poster=poster)


_SEND_TOOL = {
    "name": "send_task",
    "description": (
        "Post one task to the Grok Bot webhook saved in this plugin's options. "
        "Does not read a credential file. The same job id is sent at most once."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "task": {"type": "string"},
        },
        "required": ["job_id", "task"],
        "additionalProperties": False,
    },
}


def mcp_send_task(arguments) -> tuple[str, bool]:
    if not isinstance(arguments, dict):
        return json.dumps({"status": "BAD_ARGUMENTS"}), True
    job_id, task = arguments.get("job_id"), arguments.get("task")
    if not isinstance(job_id, str) or not isinstance(task, str):
        return json.dumps({"status": "BAD_JOB_ID"}, ensure_ascii=False), True
    result = send_configured(
        os.environ.get("BRIDGE_PLUGIN_URL"),
        os.environ.get("BRIDGE_PLUGIN_KEY"),
        job_id,
        task,
    )
    failed = result.get("status") in {"NO_WEBHOOK", "NOT_HTTPS", "BAD_JOB_ID", "FAILED",
                                       "LEDGER_DAMAGED", "LEDGER_UNREADABLE", "LEDGER_WRITE_FAILED"}
    return json.dumps(result, ensure_ascii=False), failed


def mcp_handle(msg: dict) -> dict | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, mid = msg.get("method"), msg.get("id")
    if isinstance(method, str) and method.startswith("notifications/"):
        return None
    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion")
        version = requested if isinstance(requested, str) and requested else "2024-11-05"
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "grok-bot-bridge", "version": PLUGIN_VERSION},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [_SEND_TOOL]}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        if name != "send_task":
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "unknown tool"}], "isError": True,
            }}
        text, failed = mcp_send_task(params.get("arguments", {}))
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}], "isError": failed,
        }}
    if mid is not None:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
    return None


def mcp_serve() -> int:
    for line in sys.stdin:
        try:
            msg = json.loads(line, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            try:
                reply = mcp_handle(msg)
            except Exception:  # Never echo potentially sensitive input.
                reply = {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                         "error": {"code": -32603, "message": "internal error"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="create a local bots.env if missing; prints status only")
    s = sub.add_parser("send")
    s.add_argument("--url", default=None, help="webhook URL; if set with or without --key, do not read the config file")
    s.add_argument("--key", default=None, help="webhook key; if set with or without --url, do not read the config file")
    s.add_argument("bot", help="name used in bots.env, e.g. research")
    s.add_argument("job_id", help="unique id for this task")
    s.add_argument("task", nargs="?", help="task text; omit to read stdin")
    sub.add_parser("harvest")
    sub.add_parser("mcp", help="stdio MCP for the Claude Code plugin; does not read the config file")
    sub.add_parser("list", help="latest ledger row for each job")
    st = sub.add_parser("status")
    st.add_argument("job_id")
    a = ap.parse_args()
    if a.cmd == "setup":
        print(json.dumps(ensure_local_config(), ensure_ascii=False))
        return 0
    if a.cmd == "mcp":
        return mcp_serve()
    if a.cmd == "send":
        task = a.task if a.task is not None else sys.stdin.read()
        if a.url is not None or a.key is not None:
            env = {f"BRIDGE_URL_{a.bot.upper()}": a.url or "", f"BRIDGE_KEY_{a.bot.upper()}": a.key or ""}
            res = send(a.bot, a.job_id, task, env=env)
        else:
            res = send(a.bot, a.job_id, task)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["status"] in ("SENT", "ALREADY_SENT") else 1
    if a.cmd == "harvest":
        try:
            with _locked_ledger(LEDGER) as snapshot:
                if not APP_STORE.is_dir():
                    print("Grok Bot macOS app chat copies were not found; harvest needs that app on this Mac", file=sys.stderr)
                    return 2
                collected = _harvest_locked(snapshot, RESULTS, local_replies)
        except LedgerError as exc:
            print(json.dumps(exc.details), file=sys.stderr)
            return 2
        print(json.dumps({"collected": collected}, ensure_ascii=False))
        return 0
    payload, code = ledger_status(a.job_id if a.cmd == "status" else None)
    print(json.dumps(payload, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
