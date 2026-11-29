"""Cross-process serialization for credential read-modify-write operations."""

import os
import time
from contextlib import contextmanager
from functools import wraps


@contextmanager
def credential_lock(path):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        locked = False
        deadline = time.monotonic() + 10
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                while not locked:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Timed out waiting for credentials lock")
                        time.sleep(0.05)
            else:
                import fcntl
                while not locked:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Timed out waiting for credentials lock")
                        time.sleep(0.05)
            yield
        finally:
            if locked:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def locked_credentials(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with credential_lock(self.credentials_path):
            return method(self, *args, **kwargs)
    return wrapped
