"""Interactive PostgreSQL IAM login through a managed SSM tunnel."""

import os
import shutil
import ssl
import subprocess
import tempfile

import requests


RDS_CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"


def root_certificate(path=None):
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        ssl.create_default_context(cafile=path)
        return path
    path = os.path.expanduser("~/.aws-auth/rds-global-bundle.pem")
    if os.path.isfile(path):
        ssl.create_default_context(cafile=path)
        return path
    response = requests.get(RDS_CA_URL, timeout=30)
    response.raise_for_status()
    # Validate before installing the downloaded trust bundle.
    ssl.create_default_context(cadata=response.text)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path), delete=False) as handle:
            temporary = handle.name
            handle.write(response.text)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return path


def validate_client(database, username):
    if database["engine"] not in ("postgres", "aurora-postgresql"):
        raise ValueError("One-command IAM login currently supports PostgreSQL; omit --username for a tunnel only")
    if not database["iam_auth"]:
        raise ValueError("IAM database authentication is not enabled for this database")
    if not username.strip() or any(char in username for char in "\r\n\0"):
        raise ValueError("A valid database username is required")
    if not shutil.which("psql"):
        raise ValueError("Required executable missing: psql. Install the PostgreSQL client, or omit --username for a tunnel only")


def _conninfo(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _passfield(value):
    value = str(value)
    if any(char in value for char in "\r\n\0"):
        raise ValueError("Database connection values must not contain newlines or null bytes")
    return value.replace("\\", "\\\\").replace(":", "\\:")


def connect_postgres(manager, tunnel, target, database, username, dbname, local_port, certificate):
    """Keep the token in a private temporary passfile, outside argv and environment."""
    parameters = {"host": database["endpoint"], "hostaddr": "127.0.0.1", "port": local_port,
                  "dbname": dbname, "user": username, "sslmode": "verify-full",
                  "sslrootcert": certificate, "connect_timeout": 15}
    connection = " ".join(f"{key}={_conninfo(value)}" for key, value in parameters.items())
    with tunnel.background(target, database["endpoint"], database["port"], local_port):
        token = manager.auth_token(database, username)
        with tempfile.TemporaryDirectory(prefix="aws-auth-db-") as directory:
            path = os.path.join(directory, "pgpass")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
                handle.write(":".join(_passfield(value) for value in (
                    database["endpoint"], local_port, dbname, username, token)) + "\n")
                temporary = handle.name
            os.replace(temporary, path)
            env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
            env["PGPASSFILE"] = path
            print("Opening PostgreSQL with IAM authentication. Use \\q to exit and close the tunnel.", flush=True)
            return subprocess.run(["psql", "--no-psqlrc", "--no-password", "--dbname", connection],
                                  env=env, check=False).returncode
