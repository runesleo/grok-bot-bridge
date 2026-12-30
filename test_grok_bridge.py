import os, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
import base64, json, re, struct, sys
from pathlib import Path
import grok_bridge as g

ROOT = Path(__file__).resolve().parent

ENV = {"BRIDGE_URL_RESEARCH": "https://example.invalid/hook", "BRIDGE_KEY_RESEARCH": "k"}


def test_send_once_and_unknown_not_counted(tmp_path):
    led, calls = tmp_path / "sent.jsonl", []
    ok = lambda u, k, b: calls.append(b) or 200
    assert g.send("research", "j1", "t", ledger=led, env=ENV, poster=ok)["status"] == "SENT"
    assert g.send("research", "j1", "t", ledger=led, env=ENV, poster=ok)["status"] == "ALREADY_SENT"
    assert len(calls) == 1

    def boom(u, k, b):
        raise TimeoutError()
    assert g.send("research", "j2", "t", ledger=led, env=ENV, poster=boom)["status"] == "UNKNOWN"
    assert g.send("research", "j2", "t", ledger=led, env=ENV, poster=ok)["status"] == "ALREADY_SENT"  # UNKNOWN is never resent
    assert len(calls) == 1
    assert g.send("other", "j3", "t", ledger=led, env=ENV, poster=ok)["status"] == "NO_WEBHOOK"
    assert g.send("research", "../../x", "t", ledger=led, env=ENV, poster=ok)["status"] == "BAD_JOB_ID"
    plain = {"BRIDGE_URL_RESEARCH": "http://example.invalid/hook", "BRIDGE_KEY_RESEARCH": "k"}
    assert g.send("research", "j4", "t", ledger=led, env=plain, poster=ok)["status"] == "NOT_HTTPS"
    assert len(calls) == 1


def test_harvest_from_app_store(tmp_path):
    led, res, store = tmp_path / "sent.jsonl", tmp_path / "results", tmp_path / "store"
    store.mkdir()
    g.send("research", "j5", "t", ledger=led, env=ENV, poster=lambda u, k, b: 200)
    name = base64.b32encode(b"acct.transcript.replicas.abc").decode().rstrip("=").lower()
    msgs = [{"kind": "send-message", "timestampMs": 1, "message": {"type": "text", "content": "BRIDGE_DUP j5"}},
            {"kind": "send-message", "timestampMs": 2, "message": {"type": "text", "content": "BRIDGE_RESULT j5\n结果 {x}"}}]
    blob = b"\x00\x01hdr" + "".join(json.dumps(m, ensure_ascii=False) for m in msgs).encode()
    (store / f"{name}.blob").write_bytes(blob)
    assert g.harvest(ledger=led, results=res, reader=lambda: g.local_replies(store)) == ["j5"]
    assert "结果 {x}" in (res / "j5.md").read_text(encoding="utf-8")
    replied = [json.loads(line) for line in led.read_text(encoding="utf-8").splitlines()]
    assert replied[-1]["result"] == "j5.md"
    assert g.harvest(ledger=led, results=res, reader=lambda: g.local_replies(store)) == []


def test_duplicate_marker_is_not_a_result(tmp_path):
    led, res = tmp_path / "sent.jsonl", tmp_path / "results"
    assert g.send("research", "j6", "t", ledger=led, env=ENV, poster=lambda u, k, b: 200)["status"] == "SENT"
    assert g.send("research", "j6", "again", ledger=led, env=ENV, poster=lambda u, k, b: 200)["status"] == "ALREADY_SENT"
    assert g.harvest(ledger=led, results=res, reader=lambda: [{"content": "BRIDGE_DUP j6", "ts": 1}]) == []
    assert not (res / "j6.md").exists()
    assert g.harvest(ledger=led, results=res, reader=lambda: [{"content": "BRIDGE_RESULT j6\nok", "ts": 2}]) == ["j6"]
    assert (res / "j6.md").read_text(encoding="utf-8").startswith("BRIDGE_RESULT j6\n")


def test_setup_creates_private_stub_and_hides_values(tmp_path, monkeypatch, capsys):
    home = tmp_path / "fresh"
    monkeypatch.setattr(g, "HOME", home)
    monkeypatch.setattr(sys, "argv", ["grok_bridge.py", "setup"])
    assert g.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"status": "NEED_WEBHOOK", "created": True, "bots": []}
    env_path = home / "bots.env"
    assert (env_path.stat().st_mode & 0o777) == 0o600
    assert (home.stat().st_mode & 0o777) == 0o700
    stub = env_path.read_text(encoding="utf-8")
    assert "https://" not in stub
    assert "/Users/" not in stub
    assert "BRIDGE_KEY_RESEARCH=" in stub

    env_path.write_text(
        "BRIDGE_URL_RESEARCH=https://example.invalid/hook\nBRIDGE_KEY_RESEARCH=fixture-key\n",
        encoding="utf-8",
    )
    again = g.ensure_local_config(home)
    assert again == {"status": "READY", "created": False, "bots": ["RESEARCH"]}
    assert "fixture-key" not in json.dumps(again)
    assert "example.invalid" not in json.dumps(again)
    assert "fixture-key" in env_path.read_text(encoding="utf-8")

    clear = tmp_path / "clear"
    clear.mkdir()
    (clear / "bots.env").write_text(
        "BRIDGE_URL_RESEARCH=http://example.invalid/hook\nBRIDGE_KEY_RESEARCH=fixture-key\n",
        encoding="utf-8",
    )
    refused = g.ensure_local_config(clear)
    assert refused["status"] == "NEED_WEBHOOK"
    assert "fixture-key" not in json.dumps(refused)
    assert "example.invalid" not in json.dumps(refused)

    calls = []
    bare = tmp_path / "bare"
    assert g.ensure_local_config(bare)["status"] == "NEED_WEBHOOK"
    assert g.send(
        "research", "j9", "t", ledger=tmp_path / "sent.jsonl", env=g.load_env(bare / "bots.env"),
        poster=lambda u, k, b: calls.append(b) or 200,
    )["status"] == "NO_WEBHOOK"
    assert calls == []


def _no_file(*_a, **_k):
    raise AssertionError("read config file")


def test_configured_send_never_reads_config_file(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "load_env", _no_file)
    calls = []
    res = g.send_configured(
        "https://example.invalid/hook", "secret-key", "j10", "hello",
        ledger=tmp_path / "sent.jsonl", poster=lambda u, k, b: calls.append((u, k, b)) or 200,
    )
    assert res["status"] == "SENT"
    assert calls == [("https://example.invalid/hook", "secret-key", {"job_id": "j10", "task": "hello"})]
    assert "secret-key" not in json.dumps(res)
    assert "example.invalid" not in json.dumps(res)


def test_unsubstituted_plugin_option_is_not_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "load_env", _no_file)
    calls = []
    res = g.send_configured(
        "${user_config.bridge_url}", "${user_config.bridge_key}", "j11", "t",
        ledger=tmp_path / "sent.jsonl", poster=lambda u, k, b: calls.append(b) or 200,
    )
    assert res["status"] == "NO_WEBHOOK"
    assert calls == []


def test_cli_send_without_flags_reads_config_file(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / "bots.env"
    env_path.write_text(
        "BRIDGE_URL_RESEARCH=https://example.invalid/hook\nBRIDGE_KEY_RESEARCH=k\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(g, "ENV", env_path)
    monkeypatch.setattr(g, "LEDGER", tmp_path / "sent.jsonl")
    monkeypatch.setattr(g, "post", lambda u, k, b, timeout=30: 200)
    monkeypatch.setattr(sys, "argv", ["grok_bridge.py", "send", "research", "j7", "t"])
    assert g.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "SENT"


def test_cli_send_flags_skip_config_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(g, "load_env", _no_file)
    monkeypatch.setattr(g, "LEDGER", tmp_path / "sent.jsonl")
    seen = []
    monkeypatch.setattr(g, "post", lambda u, k, b, timeout=30: seen.append((u, k)) or 200)
    monkeypatch.setattr(sys, "argv", [
        "grok_bridge.py", "send", "--url", "https://example.invalid/hook", "--key", "k",
        "research", "j8", "t",
    ])
    assert g.main() == 0
    assert seen == [("https://example.invalid/hook", "k")]
    assert json.loads(capsys.readouterr().out)["status"] == "SENT"


def test_mcp_send_uses_env_and_hides_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "load_env", _no_file)
    monkeypatch.setattr(g, "LEDGER", tmp_path / "sent.jsonl")
    monkeypatch.setenv("BRIDGE_PLUGIN_URL", "https://example.invalid/hook")
    monkeypatch.setenv("BRIDGE_PLUGIN_KEY", "secret-key")
    seen = []
    monkeypatch.setattr(g, "post", lambda u, k, b, timeout=30: seen.append((u, k)) or 200)
    reply = g.mcp_handle({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "send_task", "arguments": {"job_id": "job-1", "task": "hello"}},
    })
    text = reply["result"]["content"][0]["text"]
    assert reply["result"]["isError"] is False
    assert json.loads(text)["status"] == "SENT"
    assert "secret-key" not in text
    assert "example.invalid" not in text
    assert seen == [("https://example.invalid/hook", "secret-key")]
    assert g.mcp_handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_mcp_missing_options_does_not_read_file(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "load_env", _no_file)
    monkeypatch.setattr(g, "LEDGER", tmp_path / "sent.jsonl")
    monkeypatch.delenv("BRIDGE_PLUGIN_URL", raising=False)
    monkeypatch.delenv("BRIDGE_PLUGIN_KEY", raising=False)
    reply = g.mcp_handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "send_task", "arguments": {"job_id": "job-2", "task": "hello"}},
    })
    assert reply["result"]["isError"] is True
    assert json.loads(reply["result"]["content"][0]["text"])["status"] == "NO_WEBHOOK"


def test_plugin_manifest_user_config_and_icon():
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "grok-bot-bridge"
    assert manifest["displayName"] == "Grok Bot Task Inbox"
    assert manifest["version"] == g.PLUGIN_VERSION
    url, key = manifest["userConfig"]["bridge_url"], manifest["userConfig"]["bridge_key"]
    assert url.get("sensitive") is not True
    assert key["sensitive"] is True
    env = manifest["mcpServers"]["grok-bot-bridge"]["env"]
    assert env["BRIDGE_PLUGIN_URL"] == "${user_config.bridge_url}"
    assert env["BRIDGE_PLUGIN_KEY"] == "${user_config.bridge_key}"
    icon = ROOT / manifest["icon"].removeprefix("./")
    data = icon.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR"
    assert struct.unpack(">II", data[16:24]) == (1024, 1024)


def test_plugin_commands_do_not_read_webhook_file_or_pipe_a_download():
    send = (ROOT / "commands" / "send-to-grok-bot.md").read_text(encoding="utf-8")
    results = (ROOT / "commands" / "grok-bot-results.md").read_text(encoding="utf-8")
    for text in (send, results):
        assert "bots.env" not in text
        assert "BRIDGE_URL_" not in text
        assert "BRIDGE_KEY_" not in text
        assert "${user_config." not in text
        lowered = text.lower()
        assert "curl" not in lowered and "wget" not in lowered
        assert "| sh" not in lowered and "| bash" not in lowered
    assert "send_task" in send
    assert "grok_bridge.py send" not in send
    assert "grok_bridge.py\" harvest" in results


def test_listing_readmes_use_absolute_https_links():
    link = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
    for name in ("README.md", "README.zh.md"):
        hrefs = link.findall((ROOT / name).read_text(encoding="utf-8"))
        assert hrefs
        for href in hrefs:
            assert href.startswith("https://"), (name, href)


def _cli(home, *args, code=0, stdin=""):
    # Run the real CLI with an offline tripwire, even if validation regresses.
    script = """
import grok_bridge as g
def unexpected_post(*args):
    raise SystemExit(99)
g.post = unexpected_post
raise SystemExit(g.main())
"""
    env = dict(os.environ, GROK_BRIDGE_HOME=str(home), HOME=str(home))
    env.pop("BRIDGE_PLUGIN_URL", None)
    env.pop("BRIDGE_PLUGIN_KEY", None)
    proc = subprocess.run([sys.executable, "-c", script, *args], cwd=ROOT, env=env,
                          input=stdin, text=True, capture_output=True, timeout=10)
    assert proc.returncode == code
    if args[0] == "harvest" and code:
        assert not proc.stdout
        return json.loads(proc.stderr)
    assert not proc.stderr
    if args[0] == "mcp":
        return [json.loads(line) for line in proc.stdout.splitlines()]
    return json.loads(proc.stdout)


def test_truncated_send_fails_closed(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    original = b'{"ts":1,"job_id":"job-2","bot":"r","http":200,"status":"SENT"'
    ledger.write_bytes(original)
    for job in ("job-3", "job-2"):
        result = _cli(tmp_path, "send", "r", job, "task", code=1)
        assert result == {"job_id": job, "status": "LEDGER_DAMAGED",
                          "damaged_lines": [1], "unterminated": True}
    assert _cli(tmp_path, "send", "--url", "", "--key", "", "r", "job-3", "t",
                code=1)["status"] == "LEDGER_DAMAGED"
    calls = []
    for job in ("job-3", "job-2"):
        result = g.send("research", job, "task", env=ENV, ledger=ledger, poster=lambda *a: calls.append(a))
        assert result["status"] == "LEDGER_DAMAGED"
    assert not calls
    assert ledger.read_bytes() == original


def test_valid_unterminated_row(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    original = b'{"job_id":"one","status":"SENT"}'
    ledger.write_bytes(original)
    assert g.send("research", "two", "t", ledger=ledger, env=ENV, poster=lambda *a: 200)["status"] == "SENT"
    assert ledger.read_bytes().startswith(original + b"\n{")
    assert [r["job_id"] for r in g.rows(ledger)] == ["one", "two", "two"]


def test_status_and_list(tmp_path):
    assert _cli(tmp_path, "list") == []
    assert _cli(tmp_path, "status", "missing", code=1) == {"job_id": "missing", "status": "NOT_FOUND"}
    assert _cli(tmp_path, "status", "../x", code=1) == {"job_id": "../x", "status": "BAD_JOB_ID"}
    sent = {"job_id": "z", "status": "SENT"}
    other = {"job_id": "a", "status": "UNKNOWN"}
    replied = {"job_id": "z", "status": "REPLIED", "result": "z.md", "ts": 9}
    (tmp_path / "sent.jsonl").write_text("\n".join(map(json.dumps, [sent, other, replied])))
    assert _cli(tmp_path, "status", "z") == replied
    assert _cli(tmp_path, "list") == [replied, other]


def test_damaged_middle_status_list_and_harvest(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    first = {"job_id": "one", "status": "SENT"}
    last = {"job_id": "two", "status": "UNKNOWN"}
    bad = [b"{", b"[1,2]", b"5", b'{"job_id":"a","status":"\xff"}', b'{"job_id":"a"}',
           b'{"job_id":5,"status":"SENT"}', b'{"job_id":"a","status":null}', b'{"status":"SENT"}']
    original = b"\n".join([json.dumps(first).encode(), b"", *bad, json.dumps(last).encode(), b""])
    ledger.write_bytes(original)
    error = {"status": "LEDGER_DAMAGED", "damaged_lines": list(range(3, 3 + len(bad))), "unterminated": False}
    assert _cli(tmp_path, "list", code=2) == dict(error, jobs=[first, last])
    assert _cli(tmp_path, "status", "two", code=2) == dict(error, job_id="two", last=last)
    assert _cli(tmp_path, "status", "absent", code=2) == dict(error, job_id="absent")
    assert _cli(tmp_path, "send", "r", "new", "task", code=1)["status"] == "LEDGER_DAMAGED"
    assert _cli(tmp_path, "harvest", code=2) == error
    assert not (tmp_path / "results").exists()
    assert ledger.read_bytes() == original


def test_unreadable_directory(tmp_path):
    (tmp_path / "sent.jsonl").mkdir()
    assert _cli(tmp_path, "status", "job", code=2)["status"] == "LEDGER_UNREADABLE"
    assert _cli(tmp_path, "list", code=2) == {"status": "LEDGER_UNREADABLE", "jobs": []}
    assert _cli(tmp_path, "send", "r", "job", "t", code=1)["status"] == "LEDGER_UNREADABLE"
    assert _cli(tmp_path, "harvest", code=2)["status"] == "LEDGER_UNREADABLE"


def test_mcp_errors_and_recovery(tmp_path):
    (tmp_path / "sent.jsonl").write_bytes(b"broken")
    lines = ["{", "[1,2]", "null", '{"method":"notifications/initialized"}']
    for i, args in enumerate([[], None, 5, {"job_id": "job", "task": "task"}]):
        lines.append(json.dumps({"method": "tools/call", "id": i,
                                 "params": {"name": "send_task", "arguments": args}}))
    lines.append('{"method":"missing","id":8}')
    replies = _cli(tmp_path, "mcp", stdin="\n".join(lines))
    assert len(replies) == 8
    for reply, code in zip(replies, [-32700, -32600, -32600]):
        message = "parse error" if code == -32700 else "invalid request"
        assert reply == {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}
    for reply, status in zip(replies[3:7], ["BAD_ARGUMENTS"] * 3 + ["LEDGER_DAMAGED"]):
        assert reply["result"]["isError"] is True
        assert json.loads(reply["result"]["content"][0]["text"])["status"] == status
    assert replies[-1]["error"]["code"] == -32601


def test_concurrent_send_once(tmp_path):
    if g.fcntl is None:
        from unittest import SkipTest
        raise SkipTest("flock unavailable")
    ledger = tmp_path / "new" / "sent.jsonl"
    start = threading.Barrier(2, timeout=5)
    calls = []

    def poster(_url, _key, body):
        calls.append(body["job_id"])
        time.sleep(0.1)
        return 200

    def attempt():
        start.wait()
        return g.send("research", "same", "task", ledger=ledger, env=ENV, poster=poster)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result() for f in futures) == ["ALREADY_SENT", "SENT"]
    assert calls == ["same"]
    assert [row["status"] for row in g.rows(ledger)] == ["PENDING", "SENT"]


def test_append_access_and_write_failures(tmp_path, monkeypatch):
    ledger = tmp_path / "sent.jsonl"
    ledger.touch()
    calls = []

    def poster(*args):
        calls.append(1)
        return 200

    class FailingWriter:
        def write(self, data):
            raise OSError("disk full")

        def close(self):
            pass

    original_open = Path.open
    for failure, expected in [("rb", "LEDGER_UNREADABLE"), ("a", "LEDGER_UNREADABLE"),
                              ("write", "LEDGER_WRITE_FAILED")]:
        def simulated_open(path, mode="r", **kwargs):
            if path == ledger:
                if mode == failure:
                    raise PermissionError
                if mode == "a" and failure == "write":
                    return FailingWriter()
            return original_open(path, mode, **kwargs)

        monkeypatch.setattr(Path, "open", simulated_open)
        result = g.send("research", "job", "t", ledger=ledger, env=ENV, poster=poster)
        assert result["status"] == expected
        assert not calls


def test_reservation_sync_failure(tmp_path, monkeypatch):
    ledger = tmp_path / "sent.jsonl"
    calls = []

    def fail_sync(fd):
        assert g.rows(ledger)[-1]["status"] == "PENDING"
        raise OSError("sync failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    result = g.send("research", "j", "t", ledger=ledger, env=ENV, poster=lambda *a: calls.append(1))
    assert result["status"] == "LEDGER_WRITE_FAILED"
    assert not calls


def test_crash_after_acceptance(tmp_path):
    script = """
from test_grok_bridge import ENV, g, os, Path, sys
ledger = Path(sys.argv[1])
append = g.Ledger.append
def crash(self, stream, row):
    if row["status"] == "SENT":
        os._exit(42)
    append(self, stream, row)
g.Ledger.append = crash
g.send("research", "j", "t", ledger=ledger, env=ENV, poster=lambda *a: 200)
"""
    ledger = tmp_path / "sent.jsonl"
    proc = subprocess.run([sys.executable, "-c", script, str(ledger)], cwd=ROOT, timeout=10)
    assert proc.returncode == 42
    assert _cli(tmp_path, "status", "j")["status"] == "PENDING"
    assert _cli(tmp_path, "list")[0]["status"] == "PENDING"
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "ALREADY_SENT"
    assert g.harvest(ledger=ledger, results=tmp_path / "results",
                     reader=lambda: [{"content": "BRIDGE_RESULT j\nok"}]) == ["j"]


def test_reservation_history(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    history = [("a", "PENDING"), ("b", "REPLIED"), ("c", "SENT"), ("d", "UNKNOWN"),
               ("a", "FAILED"), ("c", "FAILED"), ("d", "FAILED"), ("e", "FAILED"), ("e", "PENDING")]
    ledger.write_text("".join(json.dumps(dict(job_id=j, status=s)) + "\n" for j, s in history))
    for job in "bcde":
        assert g.send("research", job, "t", ledger=ledger, env={})["status"] == "ALREADY_SENT"
    replies = [{"content": "BRIDGE_RESULT " + j} for j in "abcde"]
    assert g.harvest(ledger=ledger, results=tmp_path / "results", reader=lambda: replies) == list("cde")
    assert g.send("research", "a", "t", ledger=ledger, env=ENV, poster=lambda *a: 200)["status"] == "SENT"


def test_http_outcomes(tmp_path):
    from urllib.error import HTTPError
    ledger = tmp_path / "sent.jsonl"
    for code in (300, 303, 307, 399, 400, 408, 429, 500, 504, 599):
        for raises in (False, True):
            def poster(*args):
                if raises:
                    raise HTTPError("", code, "", {}, None)
                return code

            job = f"j{code}-{raises}"
            expected = "FAILED" if code in (400, 429) else "UNKNOWN"
            result = g.send("research", job, "t", ledger=ledger, env=ENV, poster=poster)
            assert result == dict(job_id=job, status=expected, http=code)
            assert g.rows(ledger)[-1]["status"] == expected
            retry = g.send("research", job, "t", ledger=ledger, env=ENV, poster=lambda *a: 200)
            assert retry["status"] == ("SENT" if expected == "FAILED" else "ALREADY_SENT")


def test_strict_rows_and_job_ids(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    bad = [r'{"job_id":"j","status":"SENT","status":"FAILED"}',
           r'{"job_id":"j","status":"SENt"}',
           r'{"job_id":"j\n","status":"SENT"}',
           r'{"job_id":"../j","status":"SENT"}',
           r'{"job_id":"j","status":"SENT","x":[1e999]}',
           r'{"job_id":"j","status":"SENT","x":{"\ud800":1}}',
           r'{"job_id":"j","status":"SENT","x":["\udfff"]}']
    ledger.write_text("\n".join(bad) + "\n")
    assert _cli(tmp_path, "list", code=2) == dict(status="LEDGER_DAMAGED", jobs=[],
                                                damaged_lines=list(range(1, 8)), unterminated=False)
    assert _cli(tmp_path, "harvest", code=2)["status"] == "LEDGER_DAMAGED"
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "LEDGER_DAMAGED"
    assert g.send("research", "j\n", "t", ledger=ledger, env={})["status"] == "BAD_JOB_ID"
    assert _cli(tmp_path, "status", "j\n", code=1)["status"] == "BAD_JOB_ID"


def test_mcp_surrogate_id(tmp_path):
    lines = [json.dumps(dict(method="ping", id=i)) for i in ("\ud800", 2)]
    replies = _cli(tmp_path, "mcp", stdin="\n".join(lines))
    assert [r["id"] for r in replies] == ["\ud800", 2]


def test_alias_and_invalid_locks(tmp_path):
    if not hasattr(os, "mkfifo"):
        from unittest import SkipTest
        raise SkipTest("requires POSIX filesystem")
    ledger = tmp_path / "sent.jsonl"
    ledger.touch()
    alias = tmp_path / "other" / "sent.jsonl"
    alias.parent.mkdir()
    alias.symlink_to(ledger)
    lock = tmp_path / "sent.lock"
    assert g.send("research", "j", "t", ledger=alias, env={})["status"] == "NO_WEBHOOK"
    assert lock.is_file() and not (alias.parent / lock.name).exists()
    lock.unlink()
    lock.symlink_to(ledger)
    assert _cli(tmp_path, "send", "r", "j", "t", code=1)["status"] == "LEDGER_UNREADABLE"
    lock.unlink()
    os.mkfifo(lock)
    assert _cli(tmp_path, "harvest", code=2)["status"] == "LEDGER_UNREADABLE"


def test_readonly_lock_fallback(tmp_path, monkeypatch):
    import errno
    ledger = tmp_path / "sent.jsonl"
    ledger.write_text('{"job_id":"j","status":"SENT"}\n')
    original = os.open

    def readonly(path, flags, *args):
        if Path(path).name == "sent.lock":
            raise OSError(errno.EROFS, "read only")
        assert flags & os.O_ACCMODE == os.O_RDONLY
        return original(path, flags, *args)

    monkeypatch.setattr(os, "open", readonly)
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "ALREADY_SENT"
    calls = []
    result = g.send("research", "new", "t", ledger=ledger, env=ENV, poster=lambda *a: calls.append(1))
    assert result["status"] == "LEDGER_UNREADABLE"
    try:
        g.harvest(ledger=ledger, reader=lambda: calls.append(1))
    except g.LedgerError as exc:
        assert exc.details["status"] == "LEDGER_UNREADABLE"
    else:
        raise AssertionError("harvest requires a lock when waiting")
    ledger.write_text('{"job_id":"j","status":"REPLIED"}\n')
    assert g.harvest(ledger=ledger, reader=lambda: calls.append(1)) == []
    assert not calls
    ledger.unlink()
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "LEDGER_UNREADABLE"


def test_lock_backends(tmp_path, monkeypatch):
    from unittest.mock import Mock
    ledger = tmp_path / "sent.jsonl"
    monkeypatch.setattr(g, "fcntl", None)
    monkeypatch.setattr(g, "msvcrt", None)
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "LEDGER_UNREADABLE"
    backend = Mock()
    monkeypatch.setattr(g, "msvcrt", backend)
    assert g.send("research", "j", "t", ledger=ledger, env={})["status"] == "NO_WEBHOOK"
    assert backend.locking.call_args.args[1:] == (backend.LK_LOCK, 1)


def test_buffered_write_size_limit(tmp_path):
    if os.name != "posix":
        from unittest import SkipTest
        raise SkipTest("requires RLIMIT_FSIZE")
    script = """
import resource, signal
from test_grok_bridge import ENV, g, Path, sys
ledger = Path(sys.argv[1])
calls = []
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
def limit(size):
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
def poster(*args):
    calls.append(1)
    limit(ledger.stat().st_size)
    return 200
def send():
    return g.send("research", "j", "t", ledger=ledger, env=ENV, poster=poster)["status"]
limit(0)
assert send() == "LEDGER_WRITE_FAILED"
assert not calls and ledger.stat().st_size == 0
limit(hard)
assert send() == "LEDGER_WRITE_FAILED"
limit(hard)
assert send() == "ALREADY_SENT"
assert calls == [1]
"""
    subprocess.run([sys.executable, "-c", script, str(tmp_path / "sent.jsonl")],
                   cwd=ROOT, timeout=10, check=True)


def test_legacy_ambiguous_failures(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    jobs = [dict(job_id=str(code), status="FAILED", http=code)
            for code in (300, 303, 399, 408, 500, 599)]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in jobs))
    for row in jobs:
        assert g.send("research", row["job_id"], "t", ledger=ledger, env={})["status"] == "ALREADY_SENT"
    assert g.rows(ledger) == jobs
    replies = [{"content": "BRIDGE_RESULT " + row["job_id"]} for row in jobs]
    assert g.harvest(ledger=ledger, results=tmp_path / "results", reader=lambda: replies) == [
        row["job_id"] for row in jobs]


def test_contradictory_failures(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    ledger.write_text('{"job_id":"old","status":"FAILED"}\n'
                      '{"job_id":"a","status":"FAILED","http":200}\n'
                      '{"job_id":"b","status":"FAILED","http":299}\n')
    snapshot = g.Ledger(ledger)
    assert snapshot.error["status"] == "LEDGER_DAMAGED"
    assert snapshot.damaged_lines == [2, 3]


def test_post_does_not_follow_redirect(tmp_path, monkeypatch):
    from io import BytesIO
    from urllib.response import addinfourl
    methods = []

    def respond(self, req):
        methods.append(req.get_method())
        code = 303 if len(methods) == 1 else 404
        response = addinfourl(BytesIO(), {"location": "/other"}, req.full_url, code)
        response.msg = "response"
        return response

    monkeypatch.setattr(g.urllib.request.HTTPSHandler, "https_open", respond)
    result = g.send("research", "j", "t", ledger=tmp_path / "sent.jsonl", env=ENV)
    assert methods == ["POST"]
    assert result == dict(job_id="j", status="UNKNOWN", http=303)


def test_hardlinked_ledger(tmp_path):
    ledger = tmp_path / "sent.jsonl"
    ledger.touch()
    os.link(ledger, tmp_path / "alias")
    calls = []
    result = g.send("research", "j", "t", ledger=ledger, env=ENV, poster=lambda *a: calls.append(1))
    assert result["status"] == "LEDGER_UNREADABLE"
    assert _cli(tmp_path, "list", code=2)["status"] == "LEDGER_UNREADABLE"
    assert _cli(tmp_path, "harvest", code=2)["status"] == "LEDGER_UNREADABLE"
    assert not calls


def test_first_reservation_syncs_directory(tmp_path, monkeypatch):
    import errno
    import stat
    if os.name == "nt":
        from unittest import SkipTest
        raise SkipTest("directory sync unavailable")
    events = []

    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            assert os.path.samestat(info, tmp_path.stat())
            events.append("directory")
            raise OSError(errno.EINVAL, "unsupported")
        events.append("file")

    monkeypatch.setattr(os, "fsync", sync)
    for job in ("a", "b"):
        result = g.send("research", job, "t", ledger=tmp_path / "sent.jsonl", env=ENV,
                        poster=lambda *a: events.append("post") or 200)
        assert result["status"] == "SENT"
    assert events == ["file", "directory", "post", "file", "file", "post", "file"]
