"""Interactive PostgreSQL IAM login through a managed SSM tunnel."""

import os
import json
import shutil
import ssl
import subprocess
import tempfile

import requests

from .user_interface import UserInterface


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


def validate_client(database, username, *, require_psql=True):
    if database["engine"] not in ("postgres", "aurora-postgresql"):
        raise ValueError("One-command IAM login currently supports PostgreSQL; omit --username for a tunnel only")
    if not database["iam_auth"]:
        raise ValueError("IAM database authentication is not enabled for this database")
    if not username.strip() or any(char in username for char in "\r\n\0"):
        raise ValueError("A valid database username is required")
    if require_psql and not shutil.which("psql"):
        raise ValueError("Required executable missing: psql. Install the PostgreSQL client, or omit --username for a tunnel only")


def _conninfo(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _passfield(value):
    value = str(value)
    if any(char in value for char in "\r\n\0"):
        raise ValueError("Database connection values must not contain newlines or null bytes")
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _write_passfile(path, database, local_port, dbname, username, token):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(path), delete=False) as handle:
        temporary = handle.name
        try:
            handle.write(':'.join(_passfield(value) for value in (
                database['endpoint'], local_port, dbname, username, token)) + '\n')
        except BaseException:
            handle.close()
            os.unlink(temporary)
            raise
    try:
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def connect_postgres(manager, tunnel, target, database, username, dbname, local_port, certificate,
                     *, select_database=False, command=None, sql_file=None, csv=False):
    """Keep the token in a private temporary passfile, outside argv and environment."""
    parameters = {"host": database["endpoint"], "hostaddr": "127.0.0.1", "port": local_port,
                  "dbname": dbname, "user": username, "sslmode": "verify-full",
                  "sslrootcert": certificate, "connect_timeout": 15}
    def arguments():
        connection = ' '.join(f'{key}={_conninfo(value)}' for key, value in parameters.items())
        return ['psql', '--no-psqlrc', '--no-password', '--dbname', connection]

    with tunnel.background(target, database["endpoint"], database["port"], local_port):
        token = manager.auth_token(database, username)
        with tempfile.TemporaryDirectory(prefix="aws-auth-db-") as directory:
            path = os.path.join(directory, "pgpass")
            _write_passfile(path, database, local_port, dbname, username, token)
            env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
            env["PGPASSFILE"] = path
            if select_database:
                query = ("SELECT COALESCE(json_agg(datname ORDER BY datname), '[]'::json)::text "
                         "FROM pg_database WHERE datallowconn AND NOT datistemplate "
                         "AND has_database_privilege(oid, 'CONNECT');")
                result = subprocess.run(arguments() + ['--tuples-only', '--no-align', '--quiet',
                                        '--set=ON_ERROR_STOP=1', '--command', query],
                                        env=env, check=False, capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL)
                if result.returncode:
                    raise ValueError('Unable to list PostgreSQL databases: ' + result.stderr.strip())
                names = json.loads(result.stdout)
                if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                    raise ValueError('Unexpected PostgreSQL database list')
                selected = UserInterface.select_postgres_database(names, dbname)
                if selected is None:
                    return 0
                parameters['dbname'] = selected
                # The menu may remain open beyond the IAM token lifetime.
                token = manager.auth_token(database, username)
                _write_passfile(path, database, local_port, selected, username, token)
            argv = arguments()
            batch = command is not None or sql_file is not None
            if batch:
                argv += ['--set=ON_ERROR_STOP=1', '--pset=pager=off']
                if csv:
                    argv.append('--csv')
                if command is not None:
                    argv += ['--command', command]
                else:
                    argv += ['--file', sql_file]
            else:
                print("Opening PostgreSQL with IAM authentication. Use \\q to exit and close the tunnel.", flush=True)
                print(r"Quick help: \l databases | \dn schemas | \dt tables | \d table | \r clear input | \? help", flush=True)
            return subprocess.run(argv, env=env, check=False).returncode
