"""Exercise the activation helper with a private HOME and no real service bus."""

import os
import subprocess
import sys
import venv
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/channels/activate.sh"


def activate(home: Path) -> subprocess.CompletedProcess[str]:
    commands = home / ".local/bin"
    manager = commands / "systemctl"
    manager.write_text('#!/bin/sh\necho "$*" >> "$HOME/actions"\n')
    manager.chmod(0o700)
    return subprocess.run(
        ["bash", str(SCRIPT), "discord", "test", "123"],
        cwd=home,
        env={"HOME": str(home), "PATH": f"{commands}:{os.defpath}"},
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_activation_reports_missing_credentials_without_a_traceback(tmp_path: Path) -> None:
    commands = tmp_path / ".local/bin"
    commands.mkdir(parents=True)
    (commands / "glm").symlink_to(Path(sys.executable).with_name("glm"))
    config = tmp_path / ".config/google-lm"
    config.mkdir(parents=True)
    (config / "channels.toml").write_bytes(SCRIPT.with_name("discord.toml").read_bytes())
    result = activate(tmp_path)
    assert result.returncode != 0
    assert "Invalid channels configuration" in result.stderr
    assert "Traceback" not in result.stderr
    assert (tmp_path / "actions").read_text().splitlines() == [
        "--user is-active --quiet google-lm.service"
    ]


def test_activation_refuses_discord_without_gateway_before_binding(tmp_path: Path) -> None:
    # A successful REST credential check does not imply the installed runner
    # has the optional gateway library. Use a real empty release environment.
    release = tmp_path / "release"
    venv.EnvBuilder().create(release)
    glm = release / "bin/glm"
    glm.write_text("""#!/bin/sh
case "$*" in
  "channel accounts") echo '[{"name":"discord","channel":"discord","mode":"gateway"}]' ;;
  "channel check --account discord") echo '{"healthy":true}' ;;
  *) echo "$*" >> "$HOME/actions" ;;
esac
""")
    glm.chmod(0o700)
    commands = tmp_path / ".local/bin"
    commands.mkdir(parents=True)
    (commands / "glm").symlink_to(glm)
    result = activate(tmp_path)
    assert result.returncode != 0
    assert "discord" in result.stderr.lower() and "extra" in result.stderr.lower()
    assert (tmp_path / "actions").read_text().splitlines() == [
        "--user is-active --quiet google-lm.service"
    ]
