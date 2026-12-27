#!/usr/bin/env bash
# Rehearse install, live upgrade, code rollback and two restores in a disposable clone.
# From the repo root on Linux: timeout -k 90 1800 dev/drill-upgrade.sh 16907de HEAD </dev/null
# Optional --fixture-archive FILE accepts a trusted, plain OLD_REF backup made with
# glm archive backup --without-credentials. FILE is read once into private disk scratch.
# The old CLI verifies that copy and replaces only the freshly initialized disposable
# research notebook, before any worker starts. Imported schedules are disabled and
# queued jobs deferred in the copy. The drill issues its own token, takes new plain and
# encrypted backups and checks table counts, sources and a saved answer across upgrade,
# rollback and restores. Fake questions use a new drill source after the comparison.
# FILE is never modified. Cleanup drops the disposable schemas and removes the copied
# file, backups, home and journals. Only diagnostic logs (no row contents) remain.
# Needs the installer tools (git, uv, Node 24, pnpm, libseccomp), disk ~/agent-work/tmp,
# GLM_PORT (unused loopback port), GLM_ONNX_MODEL_PATH (local verified ONNX file), and
# GLM_TEST_ADMIN_DSN (local Oracle Free) with SYSTEM's GLM_TEST_ADMIN_PASSWORD.
# Optional DRILL_LOG_DIR sets the parent of the private per-run logs. No systemd required.
set -eu
exec python3 -I - "$0" "$@" <<'PY'
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess as sp
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import urlencode

script = sys.argv[1]
parser = argparse.ArgumentParser(prog=script)
parser.add_argument("old_ref")
parser.add_argument("new_ref")
parser.add_argument("--fixture-archive", type=Path, metavar="FILE",
                    help="plain credential-free backup made by the old release")
args = parser.parse_args(sys.argv[2:])
old_ref, new_ref, fixture = args.old_ref, args.new_ref, args.fixture_archive
work = Path.cwd()
real = Path.home()
os.umask(0o077)
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
runs = Path(script).resolve().parent
if runs == work / "dev":
    runs = real / "agent-work/runs/drill-upgrade"
logs = Path(os.environ.get("DRILL_LOG_DIR", runs)) / ("drill-" + stamp)
logs.mkdir(parents=True)
print(f"Logs {logs}", flush=True)
d = real / "agent-work/tmp" / ("glm-drill-" + stamp)
home = d / "home"
root = home / ".local/share/google-lm"
config = home / ".config/google-lm"
clone = d / "clone"
glm = root / "current/bin/glm"
service = config / "service.env"
passfile = d / "archive.pass"
admin = os.environ.get("GLM_TEST_ADMIN_USER", "SYSTEM")
password = os.environ.get("GLM_TEST_ADMIN_PASSWORD") or os.environ.get("GLM_ORACLE_PASSWORD")
dsn = os.environ.get("GLM_TEST_ADMIN_DSN", "")
port = int(os.environ.get("GLM_PORT", "0"))
slug = "research"
embedding = "oracle_onnx"
second = "recovery"
tag = "drill-candidate"
redactions = [password]
schemas: dict[str, list[str]] = {}
owned = False
before = None
supervisor = None
journal = None
env: dict[str, str] = {}
outcomes: dict[int, list[str | float]] = {}
failures: list[int] = []


class CheckFailed(Exception):
    pass


def require(condition: object, why: str) -> None:
    if not condition:
        raise CheckFailed(why)


def clean(text: str) -> str:
    for value in redactions:
        if value:
            text = text.replace(value, "[redacted]")
    return text


def log(msg: object) -> None:
    print(clean(str(msg)), file=stream, flush=True)


def run(*args: str | Path, cwd: Path | None = None, timeout: int = 120,
        extra: dict[str, str] | None = None, label: str | None = None,
        expected: int = 0) -> str:
    argv = list(map(str, args))
    log("$ " + (label or shlex.join(argv)))
    # In fixture mode never forward subprocess output, even after a failure.
    # Archive progress is on stderr and JSON results are on stdout.
    errors = sp.PIPE if "--json" in argv else sp.STDOUT
    p = sp.Popen(argv, cwd=cwd or clone, env=env | (extra or {}), stdin=sp.DEVNULL,
                 stdout=sp.PIPE, stderr=errors, start_new_session=True)
    try:
        data = p.communicate(timeout=timeout)[0].decode(errors="replace")
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        partial = p.communicate(timeout=10)[0]
        if not fixture:
            log(partial.decode(errors="replace"))
        raise
    if data and not fixture:
        log(data.rstrip())
    if p.returncode:
        log(f"exit {p.returncode}")
    require(p.returncode == expected, f"{label or shlex.join(argv)} exited {p.returncode}, expected {expected}")
    return data.strip()


def stat_owner() -> dict[str, Any]:
    result = {}
    for item in (real / ".local/bin/glm", real / ".config/google-lm"):
        try:
            s = item.lstat()
            # Do not dereference the link or open any configuration files.
            result[str(item)] = dict(dev=s.st_dev, ino=s.st_ino, mode=oct(s.st_mode),
                nlink=s.st_nlink, uid=s.st_uid, gid=s.st_gid, size=s.st_size,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)
        except FileNotFoundError:
            result[str(item)] = "absent"
    log("lstat " + json.dumps(result))
    return result


def isolate() -> None:
    global before, owned, old_commit, candidate
    require(re.fullmatch(r"(127\.0\.0\.1|localhost):[0-9]+/[a-zA-Z0-9_.-]+", dsn)
            and password and admin.upper() == "SYSTEM", "need a local Oracle Free test admin")
    require(1024 <= port < 65536 and port not in (3000, 5173, 8000), "need assigned GLM_PORT")
    onnx = Path(os.environ.get("GLM_ONNX_MODEL_PATH", "")).expanduser()
    require(onnx.is_file(), "set GLM_ONNX_MODEL_PATH to the local model to avoid any download")
    require((work / "deploy/upgrade.sh").is_file(), "run from the google-lm worktree")
    require(ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0, "cannot become Linux child subreaper")
    def discover(*args: str) -> str:
        return sp.check_output(args, timeout=20, stdin=sp.DEVNULL, text=True).strip()
    fs = discover("stat", "-f", "-c", "%T", d.parent)
    require(fs not in ("tmpfs", "ramfs"), "need disk storage")
    cache = discover("uv", "cache", "dir")
    python_dir = discover("uv", "python", "dir")
    store = Path(discover("pnpm", "store", "path"))
    store_base = store.parent if re.fullmatch(r"v\d+", store.name) else store
    before = stat_owner()
    d.mkdir()
    owned = True
    if fixture:
        require(fixture.is_file(), "fixture archive must be a regular file")
        shutil.copyfile(fixture, d / "fixture.glma")
        log("copied fixture archive to private scratch")
    config.mkdir(parents=True)
    for sub in ("tmp", "spool", "runtime", "cli", "home/.cache"):
        (d / sub).mkdir()
    env.update(HOME=str(home), PATH=os.environ["PATH"], LANG="C.UTF-8",
               GLM_INSTALL_ROOT=str(root), GLM_CONFIG_DIR=str(config),
               GLM_PORT=str(port), GLM_HOST="127.0.0.1", GLM_ONNX_MODEL_PATH=str(onnx.resolve()),
               GLM_CLI_TEMP_DIR=str(d / "cli"), GLM_SPOOL_DIR=str(d / "spool"),
               GLM_WORKER_POLL_SECONDS="0.5", GLM_WORKER_IDLE_SECONDS="0.5",
               TMPDIR=str(d / "tmp"), XDG_RUNTIME_DIR=str(d / "runtime"),
               UV_CACHE_DIR=cache, UV_PYTHON_INSTALL_DIR=python_dir,
               COREPACK_HOME=os.environ.get("COREPACK_HOME", str(real / ".cache/node/corepack")),
               COREPACK_ENABLE_AUTO_PIN="0", pnpm_config_store_dir=str(store_base),
               npm_config_store_dir=str(store_base), GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="file", NO_COLOR="1", PYTHONUNBUFFERED="1")
    os.environ.clear()
    os.environ.update(env)
    log(f"scratch={d} fs={fs} port={port} uv={cache} python={python_dir}")
    require(run("pnpm", "store", "path", cwd=d) == str(store), "wrong pnpm store")
    def resolve(ref: str) -> str:
        return run("git", "rev-parse", "--verify", "--end-of-options", ref+"^{commit}", cwd=work)
    old_commit, candidate = resolve(old_ref), resolve(new_ref)
    run("git", "clone", "--no-hardlinks", work, clone, cwd=d, timeout=240)
    run("git", "checkout", "--detach", old_commit)
    run("git", "-C", clone, "fetch", work, new_ref, timeout=240)
    require(run("git", "rev-parse", "FETCH_HEAD^{commit}") == candidate, "candidate moved")
    run("git", "tag", tag, candidate)
    # Set before install to prevent even the initial doctor from probing CLI runners.
    (config / "models.toml").write_text(
        '[defaults]\nchat="fake-chat"\nfast="fake-fast"\n'
        '[profiles.fake-chat]\nprovider="fake"\nmodel="fixture-v1"\n'
        'label="Research fixture"\ndelay=0.06\n'
        '[profiles.fake-alt]\nprovider="fake"\nmodel="fixture-v2"\n'
        'label="Alternate fixture"\ndelay=0.04\n'
        '[profiles.fake-fast]\nprovider="fake"\nmodel="fixture-fast"\nlabel="Fast fixture"\n'
    )


# Use the installed driver in a short-lived isolated interpreter. The account must
# be absent before bootstrap. Before DROP recheck the account ID and app login.
oracle = """
import json, os, re, sys, time
import oracledb
action, name, expected = sys.argv[1:]
if not re.fullmatch('GLMDRILL[A-F0-9]{20}', name):
    sys.exit('invalid drill schema')
def connect(user: str, key: str) -> oracledb.Connection:
    db = oracledb.connect(user=user, password=os.environ[key], dsn=os.environ['DRILL_DSN'],
                          tcp_connect_timeout=8)
    db.call_timeout = 30000
    return db
def application() -> oracledb.Connection:
    return connect(name, 'APP_PASSWORD')
if action == 'fence':
    with application() as db:
        print(db.cursor().execute("select object_id from user_objects where object_type='TABLE' and object_name='ARCHIVE_FENCE'").fetchone()[0])
    sys.exit()
if action == 'versions':
    with application() as db:
        print(json.dumps(db.cursor().execute('select version,name from schema_migrations order by version').fetchall()))
    sys.exit()
with connect('SYSTEM', 'ADMIN_PASSWORD') as db:
    cur = db.cursor()
    def uid() -> str:
        row = cur.execute('select user_id from all_users where username=:u', u=name).fetchone()
        return str(row[0]) if row else ''
    actual = uid()
    if action == 'absent':
        if actual:
            sys.exit('schema already exists')
    elif action == 'identity':
        if not actual:
            sys.exit('bootstrap did not create user')
        print(actual)
    elif action == 'drop' and actual:
        if expected and actual != expected:
            sys.exit('refusing to drop changed account')
        with application() as app:
            if app.cursor().execute('select user from dual').fetchone()[0] != name:
                sys.exit('application identity mismatch')
        for attempt in range(20):
            if uid() != actual:
                sys.exit('account changed')
            try:
                cur.execute('drop user ' + name + ' cascade')
                break
            except oracledb.DatabaseError as exc:
                if exc.args[0].code != 1940 or attempt == 19:
                    raise
                print('ORA-01940 awaiting session close')
                time.sleep(1)
        if uid():
            sys.exit('drop failed')
        print(name, 'dropped and absence verified')
"""


def db(action: str, details: list[str]) -> str:
    name, secret, uid = details
    params = dict(DRILL_DSN=dsn, APP_PASSWORD=secret)
    if action not in ("versions", "fence"):
        params["ADMIN_PASSWORD"] = password
    return run(old / "bin/python", "-I", "-c", oracle, action, name, uid, extra=params,
               label=f"Oracle {action} {name} {uid}".strip())


def bootstrap(book: str) -> None:
    name = "GLMDRILL" + secrets.token_hex(10).upper()
    secret = "Dr1" + secrets.token_hex(13)
    redactions.append(secret)
    info = [name, secret, ""]
    db("absent", info)
    key = f"GLM_DB_{book.upper()}_PASSWORD"
    with (config / "databases.toml").open("a") as f:
        f.write(f'\n[databases.{book}]\ndsn="{dsn}"\nuser="{name}"\npassword_env="{key}"\nquota_gb=20\n')
    with service.open("a") as f:
        f.write(f'{key}="{secret}"\n')
    schemas[book] = info
    run(glm, "db", "bootstrap", book, "--admin-user", "SYSTEM",
        "--admin-password-env", "GLM_ORACLE_PASSWORD", extra={"GLM_ORACLE_PASSWORD": password})
    info[2] = db("identity", info)
    run(glm, "db", "init", book, "--title", "Drill notebook", "--embedding", embedding, timeout=240)


def versions(book: str = slug) -> dict[int, str]:
    return dict(json.loads(db("versions", schemas[book])))


def descendants(pid: int | None = None) -> set[int]:
    parent = pid or os.getpid()
    result = set()
    for path in Path(f"/proc/{parent}/task").glob("*/children"):
        with suppress(FileNotFoundError, ProcessLookupError):
            for child in map(int, path.read_text().split()):
                result.add(child)
                result.update(descendants(child))
    return result


def drain() -> None:
    if journal is not None and not fixture:
        journal.flush()
        data = journal.read()
        if data:
            log("--- glm up journal ---")
            log(data.rstrip())
            log("--- end journal ---")


def stop() -> None:
    global supervisor, journal
    if supervisor is None:
        return
    proc = supervisor
    log(f"$ kill -TERM {proc.pid}    # children {sorted(descendants(proc.pid))}")
    already_exited = proc.poll() is not None
    if not already_exited:
        proc.terminate()
    try:
        code = proc.wait(timeout=45)
    except sp.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
        raise CheckFailed("supervisor required SIGKILL")
    finally:
        supervisor = None
        drain()
        journal.close()
        journal = None
    log(f"supervisor {proc.pid} exit {code}")
    require(not already_exited and code == 0, "unexpected supervisor exit")


def request(path: str, body: dict[str, Any] | None = None, token: str | None = None,
            book: str | None = slug, timeout: int = 60) -> dict[str, Any]:
    route = "/api/v1" + (path if book is None else f"/notebooks/{book}{path}")
    headers = {"Content-Type": "application/json"}
    if book is not None:
        headers["Authorization"] = "Bearer " + (token or owner)
    method = "POST" if body is not None else "GET"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, route, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        data = resp.read()
        log(f"{method} {route.split('?')[0]} [{('notebook token' if token else 'owner') if book else 'public'}] {resp.status}")
        if not 200 <= resp.status < 300:
            raise CheckFailed(f"{method} {route.split('?')[0]} HTTP {resp.status}")
        return json.loads(data)
    finally:
        conn.close()


def health() -> None:
    status = request("/health", book=None, timeout=3)
    require(status["status"] == "ok", "health not ok")
    require(supervisor.poll() is None and len(descendants(supervisor.pid)) >= 2,
            "API and worker are not both running")
    log(f"health {status}, pid={supervisor.pid}, children={sorted(descendants(supervisor.pid))}")


def selected() -> Path:
    release = (root / "current").resolve(strict=True)
    require((root / "venv").resolve(strict=True) == release and release.parent == root / "releases",
            "unexpected current/venv links")
    log(f"current = venv = {release}")
    return release


def start(release: Path) -> None:
    global supervisor, journal
    require(supervisor is None and selected() == release, "wrong selected release")
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    log(f"$ {glm} up")
    # Separate descriptors keep reads from moving the supervisor's write position.
    path = d / ("journal-" + secrets.token_hex(4))
    with path.open("xb") as fd:
        supervisor = sp.Popen([glm, "up"], cwd=clone, env=env, stdin=sp.DEVNULL,
                              stdout=fd, stderr=sp.STDOUT, start_new_session=True)
    journal = path.open(errors="replace")
    log(f"supervisor pid={supervisor.pid}")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and supervisor.poll() is None:
        try:
            health()
            return
        except (OSError, http.client.HTTPException):
            time.sleep(0.1)
    raise CheckFailed("glm up failed to reach health")


def version(commit: str) -> None:
    info = json.loads(run(glm, "version", "--json"))
    require(info["commit"] == info["web_commit"] == commit, "unexpected server/web revision")


def add(title: str, text: str) -> str:
    result = request("/sources", {"kind": "text", "title": title, "text": text})
    sid = result["source"]["id"]
    job = result["job"]
    require(not result["duplicate"] and job["kind"] == "source.ingest", "missing ingest job")
    deadline = time.monotonic() + 120
    while job["state"] in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.5)
        job = request("/jobs/" + job["id"])
    log(f"source {sid} ingest={job['state']} attempts={job['attempts']}")
    require(job["state"] == "succeeded", "ingest did not succeed")
    require(request("/sources/" + sid)["status"] == "ready", "source not ready")
    return sid


def passage(book: str, citation: dict[str, Any]) -> str:
    ident = citation["source_id"]
    a, b, v = citation["char_start"], citation["char_end"], citation["version"]
    content = request(f"/sources/{ident}/content?start={a}&end={b}&version={v}", book=book)
    require((content["source_id"], content["version"], content["start"], content["end"])
            == (ident, v, a, b) and citation["available"], "citation target mismatch")
    if ident in texts:
        require(citation["quote"] and citation["quote"] in content["text"]
                and content["text"] == texts[ident][a:b], "citation passage changed")
    log(f"passage {ident} version={v} range={a}:{b}")
    return content["text"]


def ask(question: str) -> dict[str, Any]:
    body = {"question": question}
    if fixture:
        body.update(model="fake-chat", source_ids=[next(iter(texts))], context_mode="full")
    answer = request("/ask", body)["message"]
    log(f"answer {answer['id']} citations={len(answer['citations'])}")
    require(answer["status"] == "completed" and answer["evidence"] == "grounded"
            and answer["citations"] and answer["model"]["provider"] == "fake", "expected cited answer")
    for cite in answer["citations"]:
        require(cite["source_id"] in texts, "fake answer cited an unexpected source")
        passage(slug, cite)
    return answer


def items(path: str, book: str = slug, token: str | None = None) -> Iterator[dict[str, Any]]:
    cursor = None
    while True:
        query = "?" + urlencode({"cursor": cursor}) if cursor else ""
        page = request(path + query, book=book, token=token)
        yield from page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            return


def saved_answer() -> dict[str, Any] | None:
    # Prefer a citation we can reopen. Still compare the stored snapshot when
    # the cited source has since been deleted, or the answer was uncited.
    fallback = None
    for thread in items("/threads"):
        for message in items("/threads/" + thread["id"] + "/messages"):
            if message["role"] != "assistant" or message["status"] != "completed":
                continue
            if any(c["available"] for c in message["citations"]):
                return message
            if not fallback or message["citations"]:
                fallback = message
    return fallback


def check_answer(book: str) -> None:
    if not original:
        log("no completed answer in original notebook")
        return
    path = "/threads/" + original["thread_id"] + "/messages"
    stored = next((m for m in items(path, book) if m["id"] == original["id"]), None)
    require(stored and stored["content"] == original["content"]
            and stored["thread_id"] == original["thread_id"]
            and stored["status"] == original["status"], "saved answer missing or changed")
    def targets(message: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [(c["chunk_id"], c["source_id"], c["version"], c["char_start"], c["char_end"],
                 c["quote"], c["marker"], c["available"]) for c in message["citations"]]
    require(targets(stored) == targets(original), "saved citations changed")
    log(f"matched original answer {stored['id']} and {len(stored['citations'])} citation snapshots")
    for cite in stored["citations"]:
        if cite["available"]:
            text = passage(book, cite)
            require(saved_text.setdefault(cite["marker"], text) == text, "saved passage changed")


def readback(expected: tuple[int, int, int, int], book: str = slug) -> None:
    sources = {s["id"]: s["status"] for s in items("/sources", book)}
    stats = request("/stats", book=book)
    messages = sum(th["message_count"] for th in items("/threads", book)) if fixture else sum(
        1 for th in items("/threads", book) for _ in items("/threads/" + th["id"] + "/messages", book))
    tokens = list(items("/tokens", book))
    counts = (len(sources), stats["chunks"], messages, len(tokens))
    log(f"{book} counts (sources, chunks, messages, tokens) = {counts}, expected {expected}")
    require(counts == expected, f"{book} counts differ")
    added = expected[0] - len(imported_sources)
    expected_sources = imported_sources | {sid: "ready" for sid in list(texts)[:added]}
    require(sources == expected_sources, "source identities or states differ")
    if not fixture:
        require(stats["sources_by_status"] == {"ready": expected[0]}, "source state differs")
    check_answer(book)
    if expected[-1]:
        require(tokens[0]["id"] == token_id, "token identity changed")
        listed = {s["id"] for s in items("/sources", book, access)}
        require(listed == set(sources), "token read mismatch")
        log("original notebook token authenticated")


baseline = (2, 2, 2, 1)
texts: dict[str, str] = {}
saved_text: dict[int, str] = {}
imported_sources: dict[str, str] = {}


def after_writes(exchanges: int, added: int) -> tuple[int, int, int, int]:
    sources, chunks, messages, tokens = baseline
    return sources + added, chunks + added, messages + 2 * exchanges, tokens


def install() -> None:
    global old, owner, initial, embedding
    isolate()
    run("deploy/install.sh", timeout=600)
    require(stat_owner() == before, "owner paths changed after installation")
    old = selected()
    values = dict(line.split("=", 1) for line in service.read_text().splitlines()
                  if line.startswith("GLM_"))
    owner = json.loads(values["GLM_OWNER_TOKEN"])
    redactions.append(owner)
    require(owner and json.loads(values["GLM_AUTH_DISABLED"]) == "false", "owner auth required")
    if fixture:
        path = d / "fixture.glma"
        manifest = json.loads(archive("show", path, "--json"))
        require(not manifest["encrypted"] and manifest["without_credentials"],
                "need a plain backup made with --without-credentials")
        # Match the archive, or restore would discard its vector tables for re-embedding.
        active, = [item for item in manifest["embedding_sets"] if item["active"]]
        embedding = active["provider"]
        require(embedding in ("fake", "oracle_onnx"), "unsupported fixture embedding")
    bootstrap(slug)
    if fixture:
        load_fixture(path, row_counts(manifest["contents"]))
    initial = versions()
    start(old)
    version(old_commit)


def exercise() -> None:
    global original, access, token_id, baseline
    if fixture:
        imported_sources.update((s["id"], s["status"]) for s in items("/sources"))
        baseline = (len(imported_sources), request("/stats")["chunks"],
                    sum(th["message_count"] for th in items("/threads")), 1)
        original = saved_answer()
    else:
        for title, text in [
            ("河岸觀測", "臺北河岸的雨量站每週三校正，測量結果收錄在藍色手冊。"),
            ("Harbor survey", "Harbor inspectors record the lighthouse temperature every Monday in a green ledger."),
        ]:
            texts[add(title, text)] = text
        original = ask("臺北河岸的雨量站何時校正？")
    result = request("/tokens", {"name": "drill-read", "scopes": ["read"]})
    access = result["token"]
    redactions.append(access)
    token_id = result["record"]["id"]
    require(access and access != owner, "missing distinct notebook token")
    readback(baseline)


def archive(*args: str | Path, encrypted: bool = False, timeout: int = 180) -> str:
    extra = {"GLM_ARCHIVE_PASSPHRASE_FILE": str(passfile)} if encrypted else {}
    if encrypted:
        log(f"GLM_ARCHIVE_PASSPHRASE_FILE={passfile} (mode 0600)")
    return run(glm, "archive", *args, extra=extra, timeout=timeout)


snapshots: dict[str, dict[str, int]] = {}


def row_counts(tables: dict[str, Any]) -> dict[str, int]:
    return {name.upper(): t["rows"] for name, t in tables.items()}


def check_import(output: str, expected: dict[str, int]) -> None:
    result = json.loads(output)
    require(result["verification"]["ok"], "archive table verification failed")
    loaded = row_counts(result["tables"])
    # The new plain importer also omits channel credentials from older backups.
    omitted = {t.upper() for t, why in result["skipped"].items()
               if not result["with_credentials"] and
               (why == "credential material" or why.startswith("refers to "))}
    require(loaded == {t: n for t, n in expected.items() if t not in omitted},
            "import counts differ from the verified archive")
    if omitted:
        log(f"credential tables omitted {sorted(omitted)}")
    log(f"verified {sum(loaded.values())} rows across {len(loaded)} loaded tables")


def load_fixture(path: Path, expected: dict[str, int]) -> None:
    result = archive("import", path, "--into", slug, "--replace", "--yes-replace", slug,
                     "--json", timeout=360)
    check_import(result, expected)
    # Never let the drill worker execute imported jobs or schedules. Both later
    # restores use snapshots taken after this change to the disposable copy.
    pause = """
import asyncio, json, os, sys
import oracledb
from pathlib import Path
from glm.db import models
from glm.store import jobs, schedules
async def main():
    async with oracledb.connect_async(user=sys.argv[1], password=os.environ["APP_PASSWORD"],
                                      dsn=os.environ["DRILL_DSN"]) as conn:
        # Doctor checks model presence even when a test notebook uses fake vectors.
        await models.load(conn, Path(os.environ["GLM_ONNX_MODEL_PATH"]))
        held = disabled = 0
        cursor = None
        while True:
            page = await jobs.list_jobs(conn, state="queued", cursor=cursor)
            for job in page.items:
                await jobs.defer(conn, job.id, 86400, "Paused for upgrade drill")
                held += 1
            cursor = page.next_cursor
            if not cursor:
                break
        for entry in await schedules.list_schedules(conn):
            if entry.enabled:
                await schedules.upsert(conn, entry.name, entry.kind, entry.spec, entry.payload,
                                       enabled=False, next_run_at=entry.next_run_at)
                disabled += 1
        await conn.commit()
        print(json.dumps([held, disabled]))
asyncio.run(main())
"""
    name, secret, _ = schemas[slug]
    counts = run(old / "bin/python", "-I", "-c", pause, name,
                 extra=dict(APP_PASSWORD=secret, DRILL_DSN=dsn), label="pause imported work")
    held, disabled = json.loads(counts)
    log(f"deferred jobs={held} disabled schedules={disabled}")


def compare_upgrade() -> None:
    save("upgraded", True)
    expected = snapshots["encrypted"].copy()
    # The export snapshot precedes its archive.export_started and archive.exported events.
    expected["AUDIT_LOG"] += 2
    actual = snapshots["upgraded"]
    changed = {t for t, n in expected.items() if actual.get(t) != n}
    added = actual.keys() - expected.keys()
    changed.update(t for t in added if actual[t] != 0)
    require(not changed, f"upgrade row counts differ for {sorted(changed)}")
    log(f"matched {len(expected)} tables including two export audit events, "
        f"{len(added)} new empty tables")


def save(kind: str, secure: bool) -> Path:
    folder = d / kind
    folder.mkdir()
    info = archive("backup", slug, "--dir", folder, "--json", encrypted=secure)
    row, = json.loads(info)
    require(row["ok"] and row["encrypted"] == secure and row["without_credentials"] != secure,
            "backup credential/encryption policy mismatch")
    path, = folder.glob("*.glma")
    if fixture:
        result = json.loads(archive("verify", path, "--json", encrypted=secure))
        require(result["ok"], "archive verification failed")
        snapshots[kind] = row_counts(result["tables"])
        log(f"{kind} rows {json.dumps(snapshots[kind], sort_keys=True)}")
    else:
        archive("verify", path, encrypted=secure)
    return path


def backup() -> None:
    global plain, encrypted
    secret = secrets.token_urlsafe(48)
    redactions.append(secret)
    passfile.write_text(secret + "\n")
    require(passfile.stat().st_mode & 0o777 == 0o600, "passphrase file not private")
    plain = save("plain", False)
    encrypted = save("encrypted", True)


def upgrade() -> None:
    global new, upgraded, instructions
    run("git", "checkout", "--detach", tag)
    expect = {int(f.name.split("_")[0]): f.name for f in (clone / "server/migrations").glob("[0-9]*_*.sql")}
    table = db("fence", schemas[slug])
    log(f"ARCHIVE_FENCE object_id={table}")
    health()
    original_pids = descendants(supervisor.pid)
    instructions = run("deploy/upgrade.sh", "--no-fetch", tag, timeout=900).splitlines()
    require(any("restart processes started by hand" in line for line in instructions),
            "missing manual restart instructions")
    keys = [line for line in service.read_text().splitlines() if line.startswith("GLM_SESSION_SECRET=")]
    require(len(keys) == 1, "expected one persistent browser session key")
    key = json.loads(keys[0].split("=", 1)[1])
    redactions.append(key)
    require(key != owner and len(key) >= 32 and service.stat().st_mode & 0o777 == 0o600,
            "invalid private session key")
    health()
    require(original_pids <= descendants(supervisor.pid), "old worker or API restarted")
    new = selected()
    require(new != old, "upgrade did not switch release")
    began = time.monotonic()
    stop()
    start(new)
    log(f"upgrade downtime (SIGTERM to health) = {time.monotonic()-began:.3f} s")
    upgraded = versions()
    log("applied " + ", ".join(name for n, name in upgraded.items() if n not in initial))
    require(upgraded == expect, "migration journal does not match candidate")
    version(candidate)
    run(glm, "doctor")
    readback(baseline)
    if fixture:
        compare_upgrade()
        text = f"In drill {stamp}, harbor inspectors record the lighthouse temperature every Monday."
        texts[add("Drill survey", text)] = text
    ask("When do harbor inspectors record the lighthouse temperature?")
    readback(after_writes(1, int(bool(fixture))))


def links(release: Path) -> None:
    for name in ("current", "venv"):
        run("ln", "-sfn", release, root / name)
    require(selected() == release, "links did not switch")


def rollback() -> None:
    stop()
    # Validate the actual instructions without evaluating shell output as code.
    prefix = "To roll back code: "
    commands = [line.removeprefix(prefix) for line in instructions if line.startswith(prefix)]
    require(len(commands) == 1, "missing or ambiguous rollback command")
    command = commands[0]
    log("print_rollback: " + command)
    require(shlex.split(command) == ["ln", "-sfn", str(old), str(root/"current"), "&&",
                                     "ln", "-sfn", str(old), str(root/"venv")],
            "unexpected rollback instructions")
    links(old)
    start(old)
    version(old_commit)
    require(versions() == upgraded, "rollback changed upgraded schema")
    report = run(glm, "doctor", expected=1)
    unknown = len(set(upgraded) - set(initial))
    require(unknown and f"unknown versions: {unknown}" in " ".join(report.split()),
            "old doctor did not report the newer migrations")
    added = int(bool(fixture))
    readback(after_writes(1, added))
    ask("What do harbor inspectors record?" if fixture else "臺北河岸測量結果收錄在哪裡？")
    text = "Rollback operators tested the tide gauge on Thursday."
    if fixture:
        text += f" Drill {stamp}."
    texts[add("Tide log", text)] = text
    readback(after_writes(2, added + 1))
    require(versions() == upgraded, "old writes changed migration journal")


def restore_old() -> None:
    log("6a encrypted replacement with the new importer while the old release is selected")
    stop()
    require(selected() == old, "old release required")
    commands = [shlex.split(line) for line in instructions if " archive import " in line
                and "--yes-replace" in line]
    importer = new / "bin/glm"
    require(commands == [[str(importer), "archive", "import", "<SLUG>-<TIMESTAMP>.glma",
                          "--into", "<SLUG>", "--replace", "--yes-replace", "<SLUG>",
                          "--with-credentials"]], "unexpected printed restore command")
    args = ["archive", "import", encrypted, "--into", slug, "--replace", "--yes-replace",
            slug, "--with-credentials"]
    extra = {"GLM_ARCHIVE_PASSPHRASE_FILE": str(passfile)}
    log(f"GLM_ARCHIVE_PASSPHRASE_FILE={passfile} (mode 0600)")
    refused = run(glm, *args, extra=extra, timeout=360, expected=4)
    require("needs_migration" in refused and versions() == upgraded,
            "old importer must refuse the newer journal without changing it")
    if fixture:
        output = run(importer, *args, "--json", extra=extra, timeout=360)
        check_import(output, snapshots["encrypted"])
    else:
        run(importer, *args, extra=extra, timeout=360)
    require(versions() == upgraded, "replacement changed migration journal")
    start(old)
    version(old_commit)
    readback(baseline)
    log("6a OK")


def restore_new() -> None:
    log("6b plain import with new release")
    stop()
    links(new)
    version(candidate)
    bootstrap(second)
    archive("status", second)
    archive("verify", plain)
    if fixture:
        output = archive("import", plain, "--into", second, "--json", timeout=360)
        check_import(output, snapshots["plain"])
    else:
        archive("import", plain, "--into", second, timeout=360)
    start(new)
    readback((*baseline[:3], 0), second)
    require(versions(second) == upgraded, "restored migrations differ")
    log("6b OK")


def restore() -> None:
    restore_old()
    restore_new()


def cleanup() -> None:
    errors = []
    def attempt(action: Callable[[], object]) -> None:
        try:
            action()
        except Exception as exc:
            errors.append(type(exc).__name__ if fixture else str(exc))
            log(type(exc).__name__ if fixture else traceback.format_exc())
    attempt(stop)
    # Reap already-exited build helpers before checking for living children.
    with suppress(ChildProcessError):
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    # A subreaper also catches a daemonized grandchild of a timed-out build.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        remaining = descendants()
        if not remaining:
            break
        log(f"leftover child PIDs {sorted(remaining)}, signal {sig}")
        for pid in remaining:
            with suppress(ProcessLookupError):
                os.kill(pid, sig)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and descendants():
            with suppress(ChildProcessError):
                os.waitpid(-1, os.WNOHANG)
            time.sleep(0.1)
    for info in schemas.values():
        attempt(lambda: db("drop", info))
    if owned:
        attempt(lambda: shutil.rmtree(d))
        log(f"{d} removed={not d.exists()}")
        if d.exists():
            errors.append("scratch remains")
    remaining = descendants()
    log(f"remaining child PIDs {sorted(remaining)}")
    if remaining:
        errors.append("child processes remain")
    if before is not None:
        if stat_owner() != before:
            errors.append("owner paths changed")
        else:
            log("owner paths unchanged")
    require(not errors, "; ".join(errors))


def step(number: int, action: Callable[[], None]) -> bool:
    global stream
    with (logs / f"step{number}.log").open("x") as stream:
        t = time.monotonic()
        log(f"{datetime.now(timezone.utc).isoformat()} {action.__name__}")
        status = "OK"
        try:
            action()
        except BaseException as exc:
            if fixture:
                log(f"{type(exc).__name__} at lines {[f.lineno for f in traceback.extract_tb(exc.__traceback__)]}")
            else:
                log(traceback.format_exc())
            reason = str(exc) if not fixture or isinstance(exc, CheckFailed) else ""
            status = "FAIL " + clean(reason or type(exc).__name__).splitlines()[0]
            failures.append(number)
            if not isinstance(exc, CheckFailed):
                raise
        finally:
            drain()
            elapsed = time.monotonic() - t
            summary = f"STEP {number} {status}"
            log(f"{summary} ({elapsed:.3f} s)")
            print(summary, flush=True)
            outcomes[number] = [status, round(elapsed, 3)]
            (logs / "result.json").write_text(json.dumps(outcomes, indent=2) + "\n")
    return status == "OK"


def interrupt(sig: int, frame: FrameType | None) -> None:
    raise InterruptedError(f"signal {sig}")


signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM)
for sig in signals:
    signal.signal(sig, interrupt)
signal.alarm(1700)
try:
    for i, phase in enumerate((install, exercise, backup, upgrade, rollback, restore), 1):
        if not step(i, phase):
            break
except BaseException:
    if not failures:
        raise
finally:
    signal.alarm(0)
    for sig in signals:
        signal.signal(sig, signal.SIG_IGN)
    step(7, cleanup)
sys.exit(1 if failures else 0)
PY
