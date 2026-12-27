"""Exercise the live harness's reservation against real TCP sockets, without a full run."""

import errno
import importlib.util
import os
import socket
import sys
from pathlib import Path

import pytest
from port_support import ephemeral_ports

spec = importlib.util.spec_from_file_location(
    "e2e_live", Path(__file__).resolve().parents[2] / "web/scripts/e2e-live.py"
)
assert spec and spec.loader
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def reserved_port(offset: int) -> int:
    base = os.getenv("GLM_PORT")
    return int(base) + offset if base else ephemeral_ports(1)[0]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux TIME_WAIT bind semantics")
def test_reservation_reuses_server_time_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    port = reserved_port(8)
    monkeypatch.setenv("GLM_PORT", str(port))
    with socket.socket() as listener, socket.socket() as client:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.settimeout(5)
        client.settimeout(5)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        client.connect(listener.getsockname())
        accepted, _ = listener.accept()
        with accepted:
            accepted.settimeout(5)
            # The server actively closes first. Complete both FIN handshakes instead
            # of sleeping and hoping the kernel has reached TIME_WAIT.
            accepted.shutdown(socket.SHUT_WR)
            assert client.recv(1) == b""
            client.shutdown(socket.SHUT_WR)
            assert accepted.recv(1) == b""
    with socket.socket() as old_reservation:
        with pytest.raises(OSError) as error:
            old_reservation.bind(("127.0.0.1", port))
        assert error.value.errno == errno.EADDRINUSE
    assert live.reserve_port() == port


def test_reservation_refuses_a_live_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    port = reserved_port(9)
    monkeypatch.setenv("GLM_PORT", str(port))
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        with pytest.raises(OSError) as error:
            live.reserve_port()
        assert error.value.errno == errno.EADDRINUSE
