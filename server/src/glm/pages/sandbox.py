"""Linux renderer launcher: deny networking, bound CPU/RSS, then exec permissioned Node.

Runs as a separate Python process, never as preexec_fn in the async server. No untrusted
code executes before the syscall filter is loaded. No shell, temp files or persistence.
"""

import ctypes
import errno
import os
import resource
import sys


def isolate() -> None:
    lib = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError("seccomp initialization failed")
    try:
        for name in ("socket", "connect", "bind", "listen", "accept", "accept4", "socketpair"):
            call = lib.seccomp_syscall_resolve_name(name.encode())
            if call < 0 or lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, call, 0) != 0:
                raise RuntimeError("seccomp rule failed")
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp load failed")
    finally:
        lib.seccomp_release(ctx)
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))


if __name__ == "__main__":
    isolate()
    os.execv(sys.argv[1], sys.argv[1:])
