"""Start one Linux process with an inherited network-denial policy (WSL 2)."""
import errno
import os
import sys


def main():
    try:
        import seccomp
    except ImportError:
        sys.exit("Install python3-seccomp for /usr/bin/python3 in Ubuntu.")
    policy = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
    # asyncio uses a local socketpair for wakeups. New network sockets and
    # connections, including those submitted through io_uring, stay disabled.
    for syscall in ("socket", "connect", "io_uring_setup"):
        policy.add_rule(seccomp.ERRNO(errno.EPERM), syscall)
    policy.load()
    os.execv(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
