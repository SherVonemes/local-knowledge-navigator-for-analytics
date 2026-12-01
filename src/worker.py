"""Trusted parser subprocess with OS-enforced network denial.

Input bytes travel through stdin only. No document path is passed to the worker.
Temporary stdout is private and bounded by RLIMIT_FSIZE; stderr is discarded.
"""
from dataclasses import asdict
import base64
import ctypes
import errno
import json
import os
from pathlib import Path
import resource
import socket
import subprocess
import sys
import tempfile
import threading
import time

from extractors import Extraction, extract

SANDBOX = '/usr/bin/sandbox-exec'
PROFILE = '(version 1) (allow default) (deny network*)'


def offline_command(argv):
    if sys.platform == 'darwin' and Path(SANDBOX).is_file():
        return argv if network_denied_here() else [SANDBOX, '-p', PROFILE, *argv]
    if sys.platform == 'linux' and Path('/usr/bin/python3').is_file():
        return ['/usr/bin/python3', '-I', str(Path(__file__).with_name('linux_offline.py').resolve()), *argv]
    raise RuntimeError('network_denial_unavailable')


def command(*args):
    return offline_command([sys.executable, str(Path(__file__).resolve()), *args])


def network_denied_here():
    """Verify local network denial, including before model initialization."""
    if sys.platform == 'linux':
        # The Linux launcher denies socket creation, regardless of destination.
        for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
            try:
                with socket.socket(family, socket.SOCK_STREAM):
                    return False
            except OSError as exc:
                if exc.errno not in {errno.EPERM, errno.EACCES}:
                    return False
        return True
    try:
        with socket.socket() as connection:
            connection.settimeout(1)
            connection.connect(('127.0.0.1', 9))
    except OSError as exc:
        return exc.errno in {errno.EPERM, errno.EACCES}
    return False


def probe_network_denial():
    """An attempted IP connection must fail with OS permission denial, not timeout."""
    try:
        result = subprocess.run(command('--probe'), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5)
        return result.returncode == 0 and result.stdout == b'denied'
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def resident_bytes(pid):
    if sys.platform == 'linux':
        try:
            pages = int(Path(f'/proc/{pid}/statm').read_text().split()[1])
        except (FileNotFoundError, ProcessLookupError):
            return 0  # The worker may exit between poll() and the read.
        return pages * os.sysconf('SC_PAGE_SIZE')
    # libproc reads RSS without spawning a privileged ps process on macOS.
    info = (ctypes.c_uint64 * 32)()
    measured = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pid_rusage(pid, 0, ctypes.byref(info))
    return info[8] if measured == 0 else 0


def run_extract(data, fmt, limits):
    payload = json.dumps({'data': base64.b64encode(data).decode(), 'format': fmt, 'limits': limits}).encode()
    output_limit = int(limits.get('output_bytes', 32 * 1024**2))
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(command(), stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL)
        def send():
            try:
                process.communicate(payload)
            except (BrokenPipeError, OSError):
                pass
        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        started = time.monotonic()
        limited = None
        while process.poll() is None:
            if time.monotonic() - started > limits['parse_seconds']:
                limited = 'parse_seconds'
                break
            if resident_bytes(process.pid) > limits['worker_memory_bytes']:
                limited = 'memory_limit'
                break
            if os.fstat(output.fileno()).st_size > output_limit:
                limited = 'output_bytes'
                break
            time.sleep(0.01)
        if limited:
            process.kill()
        sender.join(timeout=3)
        process.wait()
        if limited or process.returncode < 0 or process.returncode == 3:
            return Extraction(outcome='limited', reason=limited or 'worker_resource_limit')
        output.seek(0)
        raw = output.read(output_limit + 1)
        if len(raw) > output_limit:
            return Extraction(outcome='limited', reason='output_bytes')
        try:
            return Extraction(**json.loads(raw))
        except (ValueError, TypeError):
            return Extraction(outcome='error', reason='worker_failed')


def main():
    if sys.argv[1:] == ['--probe']:
        if network_denied_here():
            sys.stdout.write('denied')
            return 0
        return 1
    request = json.load(sys.stdin)
    limits = request['limits']
    resource.setrlimit(resource.RLIMIT_FSIZE, (int(limits.get('output_bytes', 32 * 1024**2)),) * 2)
    # Darwin rejects RLIMIT_DATA changes on this runtime; the parent enforces RSS.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # These traps supplement the OS policy, including accidental DNS requests.
    def forbidden(*args, **kwargs):
        raise PermissionError('network_disabled')
    socket.socket = forbidden
    socket.getaddrinfo = forbidden
    result = extract(base64.b64decode(request['data'], validate=True), request['format'], limits)
    encoded = json.dumps(asdict(result)).encode()
    if len(encoded) > limits.get('output_bytes', 32 * 1024**2):
        return 3
    sys.stdout.buffer.write(encoded)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
