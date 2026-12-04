"""Regression coverage for role renewal, isolation, and concurrent file writes."""

import configparser
import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from aws_auth.credential_service import ensure_profile_credentials
from aws_auth.credentials_manager import CredentialsManager
from aws_auth.cli import main
from aws_auth import mcp_server


@pytest.fixture
def creds():
    return {'aws_access_key_id': 'dummy-key', 'aws_secret_access_key': 'dummy-secret',
            'aws_session_token': 'dummy-session', 'region': 'us-west-2',
            'expiration': (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
            'sso_account_id': '111222333444', 'sso_role_name': 'ReadOnlyAccess',
            'sso_start_url': 'https://example.awsapps.com/start', 'sso_region': 'us-east-1'}


@pytest.fixture
def cm(creds):
    with patch('aws_auth.credential_service.CredentialsManager') as factory:
        manager = factory.return_value
        manager.get_unmasked_profile_credentials.return_value = creds
        yield manager


def test_valid_credentials_skip_aws_calls(cm, creds):
    creds['expiration'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with patch('aws_auth.auth_manager.AuthManager') as auth:
        assert ensure_profile_credentials('dev-readonly') == creds
        auth.assert_not_called()
        cm.migrate_legacy_sso_metadata.assert_called_once_with('dev-readonly')


@pytest.mark.parametrize('expired_sso', [True, False])
@pytest.mark.parametrize('metadata_prefix', ['', 'aws_auth_'])
def test_renew_exact_role_and_persist_before_success(cm, creds, expired_sso, metadata_prefix):
    start_url = creds['sso_start_url']
    if metadata_prefix:
        for key in ('sso_account_id', 'sso_role_name', 'sso_start_url', 'sso_region'):
            creds[metadata_prefix + key] = creds.pop(key)
    with patch('aws_auth.auth_manager.AuthManager') as factory:
        auth = factory.return_value
        auth.token_manager.get_token_info.return_value = {'isExpired': expired_sso, 'accessToken': 'dummy-token'}
        auth._attempt_token_refresh.return_value = 'dummy-renewed-token'
        renewed = {'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret',
                   'sessionToken': 'dummy-session', 'expiration': int((time.time() + 3600) * 1000)}
        auth.sso_client.get_role_credentials.return_value = renewed
        ensure_profile_credentials('dev-readonly')
        auth.sso_client.get_role_credentials.assert_called_once_with(
            'dummy-renewed-token' if expired_sso else 'dummy-token', '111222333444', 'ReadOnlyAccess')
        args = cm.write_credentials.call_args.args
        assert args[0] == ['dev-readonly'] and args[2] == 'us-west-2'
        assert args[1]['sso_start_url'] == start_url
        assert args[1]['expiration'] == renewed['expiration']


def test_expired_sso_requires_login_without_browser(cm):
    with patch('aws_auth.auth_manager.AuthManager') as factory:
        auth = factory.return_value
        auth.token_manager.get_token_info.return_value = None
        auth._attempt_token_refresh.return_value = None
        with pytest.raises(ValueError, match='SSO session expired'):
            ensure_profile_credentials('dev-readonly')
        auth.get_valid_access_token.assert_not_called()
        cm.write_credentials.assert_not_called()


def test_no_renewal_metadata_fails_honestly(cm, creds):
    del creds['sso_role_name']
    with pytest.raises(ValueError, match='renewal metadata'):
        ensure_profile_credentials('dev-readonly')
    cm.write_credentials.assert_not_called()


def test_legacy_session_is_validated(cm, creds):
    del creds['expiration']
    with patch('aws_auth.credential_service.get_caller_identity', return_value={'Account': '111222333444'}) as sts:
        assert ensure_profile_credentials('dev-readonly') == creds
        sts.assert_called_once_with('dev-readonly')


def test_credential_process_includes_expiration(capsys, creds):
    with patch('sys.argv', ['aws-auth', '--credential-process', 'dev-readonly']), \
         patch('aws_auth.cli.CredentialsManager'), patch('aws_auth.cli.ProfileManager'), \
         patch('aws_auth.credential_service.ensure_profile_credentials', return_value=creds):
        main()
    result = json.loads(capsys.readouterr().out)
    assert result['Version'] == 1 and result['Expiration'] == creds['expiration']


def test_mcp_does_not_report_success_when_only_sso_refreshes():
    with patch('aws_auth.mcp_server.get_caller_identity', return_value=None), \
         patch('aws_auth.mcp_server.ensure_profile_credentials') as renew:
        result = mcp_server.aws_ensure_credentials('dev-readonly')
        assert not result['success']
        assert result['status'] == 'identity_unverified'
        renew.assert_called_once_with('dev-readonly')


def test_mcp_login_required_guides_agent_to_same_profile(cm, monkeypatch):
    monkeypatch.setenv('AWS_PROFILE', 'dev-readonly')
    cm.get_current_profile.return_value = 'staging-admin'
    cm.get_unmasked_profile_credentials.return_value = None
    result = mcp_server.aws_ensure_credentials('dev-readonly')
    assert 'staging-admin' not in json.dumps(result)
    assert not result['success']
    assert result['status'] == 'expired_requires_login'
    assert result['profile'] == 'dev-readonly'
    assert 'run aws-auth in a terminal' in result['message']


def test_mcp_selected_profile_is_used_without_global_file_write():
    with patch('aws_auth.mcp_server.CredentialsManager') as factory, \
         patch('aws_auth.mcp_server._selected_profile', None), \
         patch('aws_auth.mcp_server.get_caller_identity', return_value={'Account': '111222333444'}) as identity:
        factory.return_value.profile_exists.return_value = True
        mcp_server.aws_switch_profile('dev-readonly')
        result = mcp_server.aws_get_caller_identity()
        assert result['profile'] == 'dev-readonly'
        identity.assert_called_with(profile_name='dev-readonly')
        factory.return_value.set_default_profile.assert_not_called()
        factory.return_value.set_current_profile.assert_not_called()


def test_concurrent_credential_writes_keep_all_profiles(tmp_path):
    path = str(tmp_path / 'aws' / 'credentials')
    def write(index):
        manager = CredentialsManager()
        manager.credentials_path = path
        manager.aws_dir = os.path.dirname(path)
        manager.write_credentials([f'dev-readonly-{index}'], {
            'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session',
            'expiration': int((time.time() + 3600) * 1000)}, 'us-west-2')
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(write, range(16)))
    config = configparser.ConfigParser()
    config.read(path)
    assert len(config.sections()) == 16
    assert 'default' not in config.sections()
    assert config['dev-readonly-0']['expiration'].endswith('Z')
    if os.name != 'nt':
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert {entry.name for entry in (tmp_path / 'aws').iterdir()} == {'credentials', 'credentials.lock'}


def _write_profile_in_process(arguments):
    path, index = arguments
    manager = CredentialsManager()
    manager.credentials_path = path
    manager.aws_dir = os.path.dirname(path)
    manager.write_credentials([f'dev-readonly-{index}'], {
        'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session'}, 'us-east-1')


def test_cross_process_writes_keep_all_profiles(tmp_path):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    path = str(tmp_path / 'aws' / 'credentials')
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context('spawn')) as executor:
        list(executor.map(_write_profile_in_process, [(path, index) for index in range(8)]))
    config = configparser.ConfigParser()
    config.read(path)
    assert len(config.sections()) == 8


def test_explicit_default_credential_process_does_not_use_active_profile(capsys, creds):
    with patch('sys.argv', ['aws-auth', '--credential-process', 'default']), \
         patch('aws_auth.cli.CredentialsManager'), patch('aws_auth.cli.ProfileManager'), \
         patch('aws_auth.credential_service.ensure_profile_credentials', return_value=creds) as ensure:
        main()
    ensure.assert_called_once_with('default')
    assert json.loads(capsys.readouterr().out)['Version'] == 1


def test_invalid_expiration_renews_instead_of_returning_stale_keys(cm, creds):
    creds['expiration'] = 'invalid'
    with patch('aws_auth.auth_manager.AuthManager') as factory:
        auth = factory.return_value
        auth.token_manager.get_token_info.return_value = {'isExpired': False, 'accessToken': 'dummy-token'}
        auth.sso_client.get_role_credentials.return_value = {
            'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session',
            'expiration': int((time.time() + 60) * 1000)}
        with pytest.raises(ValueError, match='too close'):
            ensure_profile_credentials('dev-readonly')
        cm.write_credentials.assert_not_called()


def test_shared_credentials_path_is_respected(tmp_path, monkeypatch):
    path = tmp_path / 'custom' / 'credentials'
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(path))
    manager = CredentialsManager()
    manager.write_credentials(['dev-readonly'], {
        'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session'}, 'us-east-1')
    assert manager.credentials_path == str(path)
    assert manager.profile_exists('dev-readonly')


def test_failed_atomic_replace_keeps_previous_credentials_and_removes_temp(tmp_path):
    manager = CredentialsManager()
    manager.credentials_path = str(tmp_path / 'credentials')
    manager.aws_dir = str(tmp_path)
    initial = {'accessKeyId': 'dummy-old', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session'}
    manager.write_credentials(['dev-readonly'], initial, 'us-east-1')
    original = (tmp_path / 'credentials').read_bytes()
    def fail_replace(source, destination):
        if os.name != 'nt':
            assert stat.S_IMODE(os.stat(source).st_mode) == 0o600
        raise OSError('Simulated replacement failure')
    with patch('aws_auth.credentials_manager.os.replace', side_effect=fail_replace):
        with pytest.raises(OSError, match='replacement failure'):
            manager.write_credentials(['staging-admin'], initial, 'us-west-2')
    assert (tmp_path / 'credentials').read_bytes() == original
    assert {entry.name for entry in tmp_path.iterdir()} == {'credentials', 'credentials.lock'}
