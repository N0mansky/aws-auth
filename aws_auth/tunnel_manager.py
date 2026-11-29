"""Foreground SSM tunnels to private TCP services."""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager


def port_available(port: int) -> bool:
    if not 1 <= port <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


class TunnelManager:
    def __init__(self, profile_name: str, region: str):
        self.profile_name = profile_name
        self.region = region

    def command(self, target: str, host: str, remote_port: int, local_port: int):
        if not re.fullmatch(r"(?:i-[0-9a-f]{8,17}|mi-[0-9a-f]{17})", target):
            raise ValueError("Target must be an EC2 or SSM managed instance ID")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
            raise ValueError("Host must be a DNS hostname or IPv4 address")
        if not 1 <= remote_port <= 65535 or not 1 <= local_port <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        cmd = ["aws", "ssm", "start-session", "--target", target,
               "--region", self.region, "--document-name", "AWS-StartPortForwardingSessionToRemoteHost",
               "--parameters", json.dumps({"host": [host], "portNumber": [str(remote_port)],
                                            "localPortNumber": [str(local_port)]})]
        if self.profile_name:
            cmd.extend(["--profile", self.profile_name])
        return cmd

    def _launch(self, target, host, remote_port, local_port, **streams):
        cmd = self.command(target, host, remote_port, local_port)
        for executable in ("aws", "session-manager-plugin"):
            if not shutil.which(executable):
                raise ValueError(f"Required executable missing: {executable}")
        if not port_available(local_port):
            raise ValueError(f"Local port {local_port} is already in use")
        options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                   else {"start_new_session": True})
        return subprocess.Popen(cmd, **options, **streams)

    def start(self, target: str, host: str, remote_port: int, local_port: int) -> int:
        process = self._launch(target, host, remote_port, local_port)
        try:
            return process.wait()
        except KeyboardInterrupt:
            return 130
        finally:
            self._stop(process)

    @staticmethod
    def _stop(process):
        if process.poll() is None:
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   capture_output=True, check=False)
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()

    @contextmanager
    def background(self, target, host, remote_port, local_port, timeout=30):
        """Wait for the local listener and always stop the tunnel after the client exits."""
        with tempfile.TemporaryFile(mode="w+b") as output:
            process = self._launch(target, host, remote_port, local_port,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + timeout
                while True:
                    if process.poll() is not None:
                        output.seek(0)
                        detail = output.read(8192).decode("utf-8", errors="replace").strip()
                        raise ValueError(f"SSM tunnel exited before opening the local port: {detail}")
                    try:
                        with socket.create_connection(("127.0.0.1", local_port), timeout=0.2):
                            break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise ValueError("Timed out waiting for SSM tunnel to open the local port")
                        time.sleep(0.1)
                yield process
            finally:
                self._stop(process)
