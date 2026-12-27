"""Local, authenticated Google LM trial. This launcher never installs system services."""

import fcntl
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[2]
CONFIG = (
    Path(os.getenv("QUICKSTART_CONFIG_DIR", "~/.config/google-lm-community"))
    .expanduser()
    .absolute()
)
BIN = ROOT / "server/.venv/bin"
GLM = str(BIN / "glm")
DB = f"glm-community-{os.getuid()}"
VOLUME = DB + "-data"
LABEL = "com.google-lm.community"
IMAGE = (
    "container-registry.oracle.com/database/free@"
    "sha256:f988b0c04c4c386cd306a2a914c0d7a9702d83acc31b064a28ad8eb6278a8fba"
)
BINDING = "127.0.0.1:15260"
SAMPLES = (
    "examples/quickstart/bird-hide.md",
    "examples/quickstart/lakeside-shuttle.md",
    "examples/quickstart/willow-loop.md",
)
MODELS = """[profiles.demo]
provider = "fake"
label = "Demo · Passage matching / 段落比對"
model = "demo"

[defaults]
chat = "demo"
fast = "demo"
"""


def database_config() -> str:
    return f"""[databases.welcome]
dsn = "{BINDING}/FREEPDB1"
user = "GLM_WELCOME"
password_file = {json.dumps(str(CONFIG / "notebook-password"), ensure_ascii=False)}
quota_gb = 12
"""


def configure() -> None:
    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=CONFIG.parent) as tmp:
            folder = Path(tmp)
            for name in ["admin-password", "notebook-password"]:
                (folder / name).write_text("Qz8" + secrets.token_hex(13) + "\n")
            for name in ["owner-token", "session-secret"]:
                (folder / name).write_text(secrets.token_urlsafe(48) + "\n")
            (folder / "databases.toml").write_text(database_config())
            (folder / "models.toml").write_text(MODELS)
            folder.rename(CONFIG)
    if CONFIG.is_symlink() or CONFIG.stat().st_uid != os.getuid() or CONFIG.stat().st_mode & 0o077:
        raise SystemExit(f"Expected a private directory / 設定目錄權限須為 0700  {CONFIG}")
    for name in [
        "admin-password",
        "notebook-password",
        "owner-token",
        "session-secret",
        "databases.toml",
        "models.toml",
    ]:
        path = CONFIG / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o077
        ):
            raise SystemExit(f"Missing or unsafe file / 請檢查檔案與權限  {path}")
    if (CONFIG / "databases.toml").read_text() != database_config():
        raise SystemExit("Unexpected local database settings / 本機資料庫設定不符，已停止")


def environment() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        PATH=f"{BIN}:{env['PATH']}",
        GLM_CONFIG_DIR=str(CONFIG),
        GLM_SPOOL_DIR=str(Path.home() / ".cache/google-lm-community/spool"),
        GLM_CLI_TEMP_DIR=str(Path.home() / ".cache/google-lm-community/cli-tmp"),
        GLM_DATABASES_FILE=str(CONFIG / "databases.toml"),
        GLM_MODELS_FILE=str(CONFIG / "models.toml"),
        GLM_CHANNELS_FILE=str(CONFIG / "channels.toml"),
        GLM_CLOUD_CONFIG_DIR=str(CONFIG),
        GLM_OCI_CONFIG_FILE=str(CONFIG / "oci.config"),
        GLM_CLOUD_READ_ONLY="true",
        GLM_HOST="127.0.0.1",
        GLM_PORT="18880",
        GLM_AUTH_DISABLED="false",
        GLM_SESSION_SECURE="false",  # Loopback HTTP only.
        GLM_OWNER_TOKEN=(CONFIG / "owner-token").read_text().strip(),
        GLM_SESSION_SECRET=(CONFIG / "session-secret").read_text().strip(),
        GLM_WEB_DIST=str(ROOT / "web/dist"),
    )
    if len(env["GLM_OWNER_TOKEN"]) < 32 or len(env["GLM_SESSION_SECRET"]) < 32:
        raise SystemExit("Incomplete credentials / 憑證不完整")
    return env


def docker(*args: str, password: str | None = None, check: bool = True) -> str:
    env = dict(os.environ)
    if password:
        env["ORACLE_PWD"] = password
    result = subprocess.run(
        ["docker", "--host", "unix:///var/run/docker.sock", *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode:
        if not check:
            return ""
        raise SystemExit(result.stderr.strip() or "Docker command failed / Docker 執行失敗")
    return result.stdout.strip()


def prepare_database() -> str:
    password = (CONFIG / "admin-password").read_text().strip()
    if not password:
        raise SystemExit("Missing Oracle password / 缺少資料庫密碼")
    owner = hashlib.sha256((CONFIG / "session-secret").read_bytes()).hexdigest()[:24]
    label = f"{LABEL}={owner}"
    exists = docker("container", "inspect", "--format", "{{.Id}}", DB, check=False)
    volume = docker("volume", "inspect", "--format", "{{json .Labels}}", VOLUME, check=False)
    if volume:
        if (json.loads(volume) or {}).get(LABEL) != owner:
            raise SystemExit("Refusing an unrelated Docker volume / 拒絕使用其他資料卷")
    elif exists:
        raise SystemExit("Expected database volume missing / 找不到原本的資料卷")
    else:
        docker("volume", "create", "--label", label, VOLUME)
    if not exists:
        docker(
            "create",
            "--name",
            DB,
            "--label",
            label,
            "--publish",
            BINDING + ":1521",
            "--mount",
            f"source={VOLUME},target=/opt/oracle/oradata",
            "-e",
            "ORACLE_PWD",
            "-e",
            "ENABLE_ARCHIVELOG=false",
            IMAGE,
            password=password,
        )
    info = json.loads(docker("container", "inspect", DB))[0]
    if (
        info["Config"]["Labels"].get(LABEL) != owner
        or info["Config"]["Image"] != IMAGE
        or info["HostConfig"]["PortBindings"]
        != {"1521/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15260"}]}
        or not any(
            m.get("Name") == VOLUME and m["Destination"] == "/opt/oracle/oradata"
            for m in info["Mounts"]
        )
    ):
        raise SystemExit("Refusing an unrelated container / 容器設定不符，已停止")
    if info["State"]["Running"]:
        raise SystemExit(f"Database already running / 資料庫已啟動  {DB}")
    return str(info["Id"])


def wait_for_api(server: subprocess.Popen[bytes]) -> None:
    # The browser should be able to connect as soon as the URL appears.
    for _ in range(120):
        if server.poll() is not None:
            break
        conn = HTTPConnection("127.0.0.1", 18880, timeout=1)
        try:
            conn.request("GET", "/health")
            if conn.getresponse().status == 200:
                return
        except (OSError, HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(0.5)
    raise SystemExit("API failed to start / 服務啟動失敗")


def serve(env: dict[str, str], container_id: str) -> int:
    print("Waiting for Oracle Free / 等候本機資料庫啟動…", flush=True)
    docker("start", container_id)
    for _ in range(300):
        state = docker(
            "inspect", "--format", "{{.State.Running}} {{.State.Health.Status}}", container_id
        )
        if state == "true healthy":
            break
        if not state.startswith("true "):
            raise SystemExit("Oracle stopped / 資料庫啟動失敗")
        time.sleep(2)
    else:
        raise SystemExit("Oracle startup timed out / 資料庫啟動逾時")

    print("Opening the notebook / 準備筆記本…", flush=True)
    subprocess.run(
        [
            GLM,
            "db",
            "bootstrap",
            "welcome",
            "--admin-user",
            "SYSTEM",
            "--admin-password-env",
            "QUICKSTART_ADMIN",
        ],
        env={
            **env,
            "QUICKSTART_ADMIN": (CONFIG / "admin-password").read_text().strip(),
        },
        stdout=subprocess.DEVNULL,
        check=True,
    )
    listing = json.loads(subprocess.check_output([GLM, "db", "list"], env=env))
    first_run = listing[0]["state"] == "uninitialized"
    if first_run:
        print("Fetching and verifying E5 / 下載並驗證 E5 模型…", flush=True)
        subprocess.run([GLM, "models", "fetch"], check=True, env=env, stdout=subprocess.DEVNULL)
    subprocess.run(
        [GLM, "db", "init", "welcome", "--title", "Lake walks · 湖畔漫步"],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    with subprocess.Popen([GLM, "up"], env=env, start_new_session=True) as server:
        try:
            wait_for_api(server)
            if first_run:
                print("Indexing three samples / 建立三份範例的索引…", flush=True)
                subprocess.run(
                    [GLM, "source", "add", "welcome", *SAMPLES, "--wait"],
                    env=env,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    timeout=180,
                )
            print(
                "Open / 開啟  http://127.0.0.1:18880\n"
                f"Sign in with the token in / 登入權杖位於  {CONFIG / 'owner-token'}\n"
                "Press Ctrl+C to stop / 按 Ctrl+C 停止服務與資料庫",
                flush=True,
            )
            if (CONFIG / "models.toml").read_text() == MODELS:
                print(
                    "Local demo uses passage matching without a generative model.\n"
                    "示範模式使用本機段落比對，未呼叫生成式模型。",
                    flush=True,
                )
            return server.wait()
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait()


def stop(signum: int, _frame: object) -> NoReturn:
    raise KeyboardInterrupt


def main() -> int:
    os.umask(0o077)
    # Do not pass another installation's credentials, registry or endpoints into the build.
    for name in list(os.environ):
        if len(sys.argv) > 1 and name == "GLM_ARCHIVE_PASSPHRASE_FILE":
            continue
        if name.upper().startswith(("GLM_", "VITE_")) or name == "DOCKER_CONTEXT":
            del os.environ[name]
    if len(sys.argv) > 1:
        if sys.argv[1] not in {"glm", "python"}:
            print("Usage / 用法  ./quickstart [glm|python ARGS…]")
            return 0 if sys.argv[1] in ("-h", "--help") else 2
        if not CONFIG.exists() or not Path(GLM).exists():
            raise SystemExit("Run ./quickstart first / 請先執行 ./quickstart")
        configure()
        os.execve(BIN / sys.argv[1], sys.argv[1:], environment())

    configure()
    lock = os.open(CONFIG, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Quickstart already running / 快速啟動已在執行中") from None
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", 18880))
    subprocess.run(["bash", "deploy/install.sh", "--check", "--local-db"], check=True)
    subprocess.run(
        ["uv", "--directory", "server", "sync", "--locked"],
        check=True,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(BIN.parent)},
    )
    subprocess.run(["pnpm", "--dir", "web", "install", "--frozen-lockfile"], check=True)
    print("Building the web app / 建置網頁介面…", flush=True)
    build = subprocess.run(
        ["pnpm", "--dir", "web", "build"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "VITE_MOCK_API": "off", "VITE_API_BASE": "/api/v1"},
    )
    if build.returncode:
        sys.stderr.buffer.write(build.stdout)
        return build.returncode
    print("Preparing the local database / 準備本機資料庫…", flush=True)
    container_id = prepare_database()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        return serve(environment(), container_id)
    finally:
        print("Stopping Oracle Free / 正在停止資料庫…", flush=True)
        docker("stop", "--timeout", "60", container_id)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
