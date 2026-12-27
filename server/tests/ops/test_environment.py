import os
from pathlib import Path

import pytest

from glm.ops import environment


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("K=  a  b\t c  \n", "a  b\t c"),
        ('K=prefix"quoted"\n', 'prefix"quoted"'),
        ('K="escaped \\$ and \\` and \\q"\n', "escaped $ and ` and \\q"),
        ("K=first\\\n second\n", "first second"),
        ("K='first\nsecond\\third'\n", "first\nsecond\\third"),
        ('K="first\nsecond\\\nthird"\n', "first\nsecondthird"),
        ("K=value\\ with\\ spaces\n", "value with spaces"),
        ('K="😀𠮷臺灣"\n', "😀𠮷臺灣"),
        ("comment without an equals sign\nK=x\n", "x"),
    ],
)
def test_systemd_environment_value_semantics(tmp_path: Path, source: str, expected: str) -> None:
    path = tmp_path / "service.env"
    path.write_text(source)
    assert environment.read(path) == {"K": expected}


def test_environment_errors_name_logical_start_without_printing_secrets(tmp_path: Path) -> None:
    path = tmp_path / "service.env"
    path.write_text('# note\nK="two\nlines"\nTOKEN=secret-do-not-echo # comment\n')
    with pytest.raises(environment.ServiceEnvError) as exc:
        environment.read(path)
    assert "service.env:4:" in str(exc.value)
    assert "secret-do-not-echo" not in str(exc.value)


def test_sudo_load_uses_invoking_users_existing_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    user_home = tmp_path / "user"
    config = user_home / ".config/google-lm"
    config.mkdir(parents=True)
    (config / "service.env").write_text('GLM_TEST_SUDO="invoking-user"\n')
    root_home = tmp_path / "root"
    root_config = root_home / ".config/google-lm"
    root_config.mkdir(parents=True)
    (root_config / "service.env").write_text('GLM_TEST_SUDO="wrong-root-config"\n')
    pw = pwd.getpwuid(os.getuid())
    fake = pwd.struct_passwd((*pw[:5], str(user_home), pw.pw_shell))
    monkeypatch.setattr(pwd, "getpwnam", lambda _: fake)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", pw.pw_name)
    monkeypatch.setenv("HOME", str(root_home))
    monkeypatch.delenv("GLM_CONFIG_DIR", raising=False)
    monkeypatch.delenv("GLM_TEST_SUDO", raising=False)
    environment.load()
    assert os.environ["GLM_TEST_SUDO"] == "invoking-user"
