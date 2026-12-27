"""OS-assigned loopback ports for subprocess listeners in parallel tests."""

import socket
from contextlib import ExitStack


def ephemeral_ports(count: int) -> list[int]:
    # Hold all reservations until the entire set is allocated, so an OS cannot
    # return the same port twice. Subprocess servers take over after we return.
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]
