"""Private token handoff lifecycle, without AWS or PostgreSQL connections."""

import json
import os
import signal
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from aws_auth.cli import create_parser
from aws_auth.connection_handoff import connect_with_token_file
from aws_auth.database_client import validate_client
from aws_auth.resource_cli import run_resource_command


@pytest.fixture
def database():
    return {'kind': 'cluster', 'endpoint': 'reader.example.com', 'port': 5432,
            'engine': 'aurora-postgresql', 'iam_auth': True}


def test_handoff_publishes_private_driver_settings_after_listener_ready(database, tmp_path, capsys):
    manager, tunnel, process = MagicMock(), MagicMock(), MagicMock()
    manager.auth_token.return_value = 'example-db-token'
    path = tmp_path / 'private' / 'session.credentials.json'
    stopped = []

    @contextmanager
    def background(*args):
        assert not path.exists()
        manager.auth_token.assert_not_called()
        try:
            yield process
        finally:
            stopped.append(True)

    tunnel.background.side_effect = background

    def wait():
        payload = json.loads(path.read_text())
        assert payload['connection'] == {
            'host': 'reader.example.com', 'hostaddr': '127.0.0.1', 'port': 15432,
            'dbname': 'appdb', 'user': 'agent_reader', 'password': 'example-db-token',
            'sslmode': 'verify-full', 'sslrootcert': 'ca.pem', 'connect_timeout': 15,
        }
        assert payload['remote_port'] == 5432
        duration = datetime.fromisoformat(payload['expires_at']) - datetime.fromisoformat(payload['issued_at'])
        assert duration.total_seconds() == 900
        if os.name != 'nt':
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.parent.stat().st_mode & 0o777 == 0o700
        return 2

    process.wait.side_effect = wait
    previous = signal.getsignal(signal.SIGTERM)
    assert connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                   'appdb', 15432, 'ca.pem', str(path)) == 2
    assert stopped and not path.exists()
    assert signal.getsignal(signal.SIGTERM) == previous
    assert 'example-db-token' not in str(capsys.readouterr())
    manager.auth_token.assert_called_once_with(database, 'agent_reader')


@pytest.mark.parametrize('failure', [KeyboardInterrupt, RuntimeError])
def test_handoff_failure_removes_secrets_and_closes_tunnel(database, tmp_path, failure):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'example-db-token'
    tunnel.background.return_value.__enter__.return_value.wait.side_effect = failure
    path = tmp_path / 'session.credentials.json'
    with pytest.raises(failure):
        connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                'appdb', 15432, 'ca.pem', str(path))
    assert not path.exists()
    tunnel.background.return_value.__exit__.assert_called_once()


def test_handoff_refuses_to_replace_existing_file(database, tmp_path):
    path = tmp_path / 'existing.credentials.json'
    path.write_text('existing-content')
    manager, tunnel = MagicMock(), MagicMock()
    with pytest.raises(ValueError, match='already exists'):
        connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                'appdb', 15432, 'ca.pem', str(path))
    assert path.read_text() == 'existing-content'
    manager.auth_token.assert_not_called()
    tunnel.background.assert_not_called()


def test_atomic_export_failure_leaves_no_secret_file(database, tmp_path):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'example-db-token'
    path = tmp_path / 'session.credentials.json'
    with patch('aws_auth.connection_handoff.os.replace', side_effect=OSError('write failed')):
        with pytest.raises(OSError, match='write failed'):
            connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                    'appdb', 15432, 'ca.pem', str(path))
    assert sorted(p.name for p in tmp_path.iterdir()) == ['session.credentials.json.lock']
    tunnel.background.return_value.__exit__.assert_called_once()


def test_export_does_not_delete_replacement_file(database, tmp_path):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'example-db-token'
    path = tmp_path / 'session.credentials.json'
    replacement = tmp_path / 'replacement'
    replacement.write_text('external-content')

    def replace_file():
        os.replace(replacement, path)
        return 0

    tunnel.background.return_value.__enter__.return_value.wait.side_effect = replace_file
    assert connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                   'appdb', 15432, 'ca.pem', str(path)) == 0
    assert path.read_text() == 'external-content'


def test_sigterm_cleans_up_and_restores_handler(database, tmp_path):
    manager, tunnel = MagicMock(), MagicMock()
    manager.auth_token.return_value = 'example-db-token'
    path = tmp_path / 'session.credentials.json'
    previous = signal.getsignal(signal.SIGTERM)

    def terminate():
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    tunnel.background.return_value.__enter__.return_value.wait.side_effect = terminate
    with pytest.raises(KeyboardInterrupt):
        connect_with_token_file(manager, tunnel, 'i-0123456789abcdef0', database, 'agent_reader',
                                'appdb', 15432, 'ca.pem', str(path))
    assert not path.exists()
    assert signal.getsignal(signal.SIGTERM) == previous


def test_export_validation_needs_no_psql(database):
    with patch('aws_auth.database_client.shutil.which', return_value=None) as which:
        validate_client(database, 'agent_reader', require_psql=False)
        which.assert_not_called()


@pytest.mark.parametrize('options', [[], ['--select-database'], ['--command', 'SELECT 1'], ['--file', '-']])
def test_export_rejects_missing_username_or_interactive_and_query_flags(options, capsys):
    args = create_parser().parse_args(['rds', 'connect', 'staging-db', '--token-file', 'session.credentials.json'] +
                                     (['--username', 'agent_reader'] if options else []) + options)
    with patch('aws_auth.resource_cli.RDSManager') as manager:
        assert run_resource_command(args) == 1
        manager.assert_not_called()
    assert '--token-file' in capsys.readouterr().err


def test_cli_export_dispatch_has_no_interactive_client(database):
    args = create_parser().parse_args(['--non-interactive', 'rds', 'connect', 'staging-db', '--reader',
                                     '--username', 'agent_reader', '--token-file', 'session.credentials.json'])
    with patch('aws_auth.resource_cli.ensure_profile_credentials'), \
         patch('aws_auth.resource_cli.RDSManager') as manager, \
         patch('aws_auth.resource_cli.BridgeManager'), \
         patch('aws_auth.resource_cli.TunnelManager'), \
         patch('aws_auth.resource_cli.validate_client') as validate, \
         patch('aws_auth.resource_cli.root_certificate', return_value='ca.pem'), \
         patch('aws_auth.resource_cli.connect_postgres') as shell, \
         patch('aws_auth.resource_cli.connect_with_token_file', return_value=0) as export:
        manager.return_value.connection.return_value = database
        assert run_resource_command(args) == 0
        validate.assert_called_once_with(database, 'agent_reader', require_psql=False)
        shell.assert_not_called()
        assert export.call_args.args[-1] == 'session.credentials.json'
