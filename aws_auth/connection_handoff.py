"""Hand a live PostgreSQL SSM tunnel and IAM token to an external client."""

import json
import os
import signal
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .file_lock import credential_lock


@contextmanager
def _graceful_termination():
    """Let agents terminate the foreground owner while retaining normal cleanup."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def connect_with_token_file(manager, tunnel, target, database, username, dbname, local_port, certificate, path):
    """Publish a private JSON handoff only after the local SSM listener is ready."""
    path = os.path.abspath(os.path.expanduser(path))
    with _graceful_termination(), credential_lock(path):
        if os.path.lexists(path):
            raise ValueError('Token file already exists; choose a new path or stop its owning session')
        with tunnel.background(target, database['endpoint'], database['port'], local_port) as process:
            token = manager.auth_token(database, username)
            issued = datetime.now(timezone.utc)
            payload = {
                'connection': {
                    'host': database['endpoint'], 'hostaddr': '127.0.0.1', 'port': local_port,
                    'dbname': dbname, 'user': username, 'password': token,
                    'sslmode': 'verify-full', 'sslrootcert': certificate, 'connect_timeout': 15,
                },
                'remote_port': database['port'],
                'issued_at': issued.isoformat(),
                'expires_at': (issued + timedelta(minutes=15)).isoformat(),
            }
            temporary = None
            owned = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                                 dir=os.path.dirname(path), delete=False) as handle:
                    temporary = handle.name
                    json.dump(payload, handle)
                    handle.write('\n')
                    owned = os.fstat(handle.fileno())
                os.replace(temporary, path)
                print(f'Tunnel ready. Private connection settings written to {path}.', flush=True)
                print('Keep this process running while the external client connects. Press Ctrl+C to stop.', flush=True)
                print('Token expires in up to 15 minutes; rerun for new connections after expiry.', flush=True)
                return process.wait()
            finally:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)
                if owned and os.path.exists(path):
                    current = os.stat(path)
                    if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                        os.unlink(path)
