"""One-command database login lifecycle; no AWS or database access."""

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from aws_auth.cli import create_parser
from aws_auth.database_client import connect_postgres, root_certificate, validate_client
from aws_auth.resource_cli import run_resource_command
from aws_auth.tunnel_manager import TunnelManager


@pytest.fixture
def database():
    return {"identifier": "staging-db", "kind": "cluster", "endpoint": "db.example.com", "port": 5432,
            "engine": "aurora-postgresql", "iam_auth": True}


def test_client_uses_temporary_password_file_and_verified_tls(database, monkeypatch, capsys):
    manager = MagicMock()
    manager.auth_token.return_value = "temporary-db-token:example\\value"
    tunnel = MagicMock()
    paths = []
    monkeypatch.setenv("PGPASSWORD", "inherited-password")
    monkeypatch.setenv("PGSERVICE", "unrelated-service")

    def run(argv, env, check):
        assert argv[:4] == ["psql", "--no-psqlrc", "--no-password", "--dbname"]
        assert "host='db.example.com'" in argv[4]
        assert "hostaddr='127.0.0.1'" in argv[4]
        assert "port='15432'" in argv[4]
        assert "sslmode='verify-full'" in argv[4]
        assert "sslrootcert='/example/ca.pem'" in argv[4]
        assert manager.auth_token.return_value not in str(argv) + str(env)
        assert "PGPASSWORD" not in env and "PGSERVICE" not in env
        path = Path(env["PGPASSFILE"])
        paths.append(path)
        assert path.read_text() == "db.example.com:15432:appdb:db_user:temporary-db-token\\:example\\\\value\n"
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
        return MagicMock(returncode=0)

    with patch("aws_auth.database_client.subprocess.run", side_effect=run):
        assert connect_postgres(manager, tunnel, "i-0123456789abcdef0", database, "db_user", "appdb",
                                15432, "/example/ca.pem") == 0
    assert not paths[0].exists()
    assert manager.auth_token.return_value not in capsys.readouterr().out
    manager.auth_token.assert_called_once_with(database, "db_user")
    tunnel.background.assert_called_once_with("i-0123456789abcdef0", "db.example.com", 5432, 15432)


@pytest.mark.parametrize("failure", [KeyboardInterrupt, OSError])
def test_client_failure_removes_password_file_and_closes_tunnel(database, failure):
    manager = MagicMock()
    manager.auth_token.return_value = "temporary-db-token"
    paths = []
    stopped = []
    tunnel = MagicMock()

    @contextmanager
    def background(*args):
        try:
            yield
        finally:
            stopped.append(True)

    tunnel.background.side_effect = background

    def run(argv, env, check):
        paths.append(Path(env["PGPASSFILE"]))
        raise failure()

    with patch("aws_auth.database_client.subprocess.run", side_effect=run):
        with pytest.raises(failure):
            connect_postgres(manager, tunnel, "i-0123456789abcdef0", database, "db_user", "postgres", 5432, "ca.pem")
    assert stopped and not paths[0].exists()


@pytest.mark.parametrize("engine,iam,executable,message", [
    ("mysql", True, "psql", "supports PostgreSQL"),
    ("postgres", False, "psql", "not enabled"),
    ("postgres", True, None, "missing: psql"),
])
def test_preflight_reports_prerequisites(database, engine, iam, executable, message):
    with patch("aws_auth.database_client.shutil.which", return_value=executable):
        with pytest.raises(ValueError, match=message):
            validate_client(dict(database, engine=engine, iam_auth=iam), "db_user")


def test_ca_download_validation_and_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with patch("aws_auth.database_client.requests.get") as get, \
         patch("aws_auth.database_client.ssl.create_default_context") as validate:
        get.return_value.text = "example-certificate"
        path = root_certificate()
        assert Path(path).read_text() == "example-certificate"
        validate.assert_called_once_with(cadata="example-certificate")
        assert root_certificate() == path
        assert get.call_count == 1
        validate.assert_called_with(cafile=path)


def test_invalid_ca_is_never_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with patch("aws_auth.database_client.requests.get"), \
         patch("aws_auth.database_client.ssl.create_default_context", side_effect=ValueError("Invalid CA")):
        with pytest.raises(ValueError, match="Invalid CA"):
            root_certificate()
    assert not (tmp_path / ".aws-auth/rds-global-bundle.pem").exists()


def test_cli_single_command_dispatch(database):
    args = create_parser().parse_args(["rds", "connect", "staging-db", "--username", "db_user"])
    assert args.database == "postgres"
    with patch("aws_auth.resource_cli.ensure_profile_credentials"), \
         patch("aws_auth.resource_cli.RDSManager") as manager, \
         patch("aws_auth.resource_cli.BridgeManager") as bridges, \
         patch("aws_auth.resource_cli.TunnelManager") as tunnels, \
         patch("aws_auth.resource_cli.validate_client"), \
         patch("aws_auth.resource_cli.root_certificate", return_value="ca.pem"), \
         patch("aws_auth.resource_cli.connect_postgres", return_value=3) as connect:
        manager.return_value.connection.return_value = database
        bridges.return_value.select.return_value = "i-0123456789abcdef0"
        assert run_resource_command(args) == 3
        connect.assert_called_once_with(manager.return_value, tunnels.return_value, "i-0123456789abcdef0",
                                        database, "db_user", "postgres", 5432, "ca.pem",
                                        select_database=False, command=None, sql_file=None, csv=False)
        tunnels.return_value.start.assert_not_called()


@pytest.mark.parametrize("failure", ["exit", "timeout", "interrupt", "client"])
def test_background_tunnel_always_stops(failure):
    tunnel = TunnelManager("staging-admin", "us-east-1")
    process = MagicMock()
    process.poll.return_value = 1 if failure == "exit" else None
    exception = KeyboardInterrupt if failure == "interrupt" else ValueError
    connection = MagicMock()
    connection.side_effect = (None if failure == "client" else
                              KeyboardInterrupt if failure == "interrupt" else OSError)
    with patch.object(tunnel, "_launch", return_value=process), patch.object(tunnel, "_stop") as stop, \
         patch("aws_auth.tunnel_manager.socket.create_connection", connection), \
         patch("aws_auth.tunnel_manager.time.monotonic", side_effect=[0, 31]):
        with pytest.raises(exception):
            with tunnel.background("i-0123456789abcdef0", "db.example.com", 5432, 15432):
                raise ValueError("client failed")
        stop.assert_called_once_with(process)


def test_background_waits_for_listener_then_closes():
    tunnel = TunnelManager("staging-admin", "us-east-1")
    process = MagicMock()
    process.poll.return_value = None
    with patch.object(tunnel, "_launch", return_value=process), patch.object(tunnel, "_stop") as stop, \
         patch("aws_auth.tunnel_manager.socket.create_connection", side_effect=[OSError, MagicMock()]), \
         patch("aws_auth.tunnel_manager.time.sleep"):
        with tunnel.background("i-0123456789abcdef0", "db.example.com", 5432, 15432):
            stop.assert_not_called()
        stop.assert_called_once_with(process)


@pytest.mark.parametrize('option,value', [('command', 'SELECT 1;'), ('sql_file', 'queries.sql'), ('sql_file', '-')])
def test_batch_query_stops_on_error_and_propagates_exit(database, option, value):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'temporary-db-token'
    with patch('aws_auth.database_client.subprocess.run') as run:
        run.return_value.returncode = 3
        assert connect_postgres(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                'appdb', 5432, 'ca.pem', csv=True, **{option: value}) == 3
        argv = run.call_args.args[0]
        assert '--set=ON_ERROR_STOP=1' in argv
        assert '--pset=pager=off' in argv and '--csv' in argv
        assert argv[-2:] == ['--command' if option == 'command' else '--file', value]
        assert manager.auth_token.return_value not in str(argv)
        assert not Path(run.call_args.kwargs['env']['PGPASSFILE']).exists()


@pytest.mark.parametrize('selected', ["app:db'example", None])
def test_database_picker_reconnects_and_refreshes_token_or_cancels(database, selected):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.side_effect = ['temporary-before', 'temporary-after']
    paths = []

    def run(argv, env, check, **kwargs):
        path = Path(env['PGPASSFILE'])
        paths.append(path)
        if kwargs.get('capture_output'):
            assert "dbname='postgres'" in argv[4]
            assert 'has_database_privilege' in argv[-1]
            assert kwargs['stdin'] is not None
            return MagicMock(returncode=0, stdout='["postgres", "appdb"]', stderr='')
        assert "dbname='app:db\\'example'" in argv[4]
        assert "app\\:db'example:agent_reader:temporary-after" in path.read_text()
        return MagicMock(returncode=0)

    with patch('aws_auth.database_client.subprocess.run', side_effect=run) as execute, \
         patch('aws_auth.database_client.UserInterface.select_postgres_database', return_value=selected):
        assert connect_postgres(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                'postgres', 5432, 'ca.pem', select_database=True) == 0
        assert execute.call_count == (2 if selected else 1)
        assert manager.auth_token.call_count == (2 if selected else 1)
    assert all(not path.exists() for path in paths)
    tunnel.background.return_value.__exit__.assert_called_once()


def test_picker_query_failure_never_opens_session(database):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'temporary-db-token'
    with patch('aws_auth.database_client.subprocess.run') as run, \
         patch('aws_auth.database_client.UserInterface.select_postgres_database') as picker:
        run.return_value = MagicMock(returncode=2, stderr='connection refused')
        with pytest.raises(ValueError, match='Unable to list.*connection refused'):
            connect_postgres(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                             'postgres', 5432, 'ca.pem', select_database=True)
        picker.assert_not_called()
        assert not Path(run.call_args.kwargs['env']['PGPASSFILE']).exists()
    tunnel.background.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize('responses,expected', [(['2'], 'appdb'), ([''], 'postgres'),
                                              (['bad', '9', '2'], 'appdb'), (['q'], None)])
def test_database_menu_selection(responses, expected):
    from aws_auth.user_interface import UserInterface
    with patch('builtins.input', side_effect=responses):
        assert UserInterface.select_postgres_database(['postgres', 'appdb'], 'postgres') == expected


@pytest.mark.parametrize('options,message', [
    (['--command', 'SELECT 1'], 'require --username'),
    (['--username', 'agent_reader', '--csv'], 'requires --command or --file'),
    (['--username', 'agent_reader', '--select-database', '--command', 'SELECT 1'], 'interactive terminal'),
    (['--username', 'agent_reader', '--select-database'], 'interactive terminal'),
])
def test_invalid_query_options_fail_before_aws_calls(options, message, capsys):
    args = create_parser().parse_args(['--non-interactive', 'rds', 'connect', 'staging-db'] + options)
    with patch('aws_auth.resource_cli.RDSManager') as manager:
        assert run_resource_command(args) == 1
        manager.assert_not_called()
    assert message in capsys.readouterr().err


def test_reader_writer_flags_are_explicit_and_exclusive():
    parser = create_parser()
    assert parser.parse_args(['rds', 'connect', 'staging-db', '--reader']).reader
    assert not parser.parse_args(['rds', 'connect', 'staging-db', '--writer']).reader
    with pytest.raises(SystemExit):
        parser.parse_args(['rds', 'connect', 'staging-db', '--reader', '--writer'])


def test_batch_progress_is_separate_from_results(database, capsys):
    args = create_parser().parse_args(['rds', 'connect', 'staging-db', '--username', 'agent_reader',
                                     '--database', 'appdb', '--reader', '--command', 'SELECT 1', '--csv'])
    with patch('aws_auth.resource_cli.ensure_profile_credentials'), \
         patch('aws_auth.resource_cli.RDSManager') as manager, \
         patch('aws_auth.resource_cli.BridgeManager') as bridges, \
         patch('aws_auth.resource_cli.TunnelManager'), \
         patch('aws_auth.resource_cli.validate_client'), \
         patch('aws_auth.resource_cli.root_certificate', return_value='ca.pem'), \
         patch('aws_auth.resource_cli.connect_postgres', return_value=0) as connect:
        manager.return_value.connection.return_value = database
        bridges.return_value.select.return_value = 'i-0123456789abcdef0'
        assert run_resource_command(args) == 0
        assert connect.call_args.kwargs['command'] == 'SELECT 1'
        assert connect.call_args.kwargs['csv'] is True
        manager.return_value.connection.assert_called_once_with('staging-db', True, None)
    result = capsys.readouterr()
    assert result.out == ''
    assert 'Endpoint selection: reader' in result.err
