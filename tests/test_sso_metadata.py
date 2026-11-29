"""Verify saved role metadata does not activate botocore's native SSO provider."""

import time

import boto3

from aws_auth.credentials_manager import CredentialsManager


def test_saved_role_uses_shared_credentials_without_aws_cli_token_cache(tmp_path, monkeypatch):
    credentials_path = tmp_path / 'credentials'
    config_path = tmp_path / 'config'
    config_path.write_text('')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials_path))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config_path))
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    for name in ('AWS_PROFILE', 'AWS_DEFAULT_PROFILE', 'AWS_ACCESS_KEY_ID',
                 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    manager = CredentialsManager()
    manager.write_credentials(['staging-admin'], {
        'accessKeyId': 'dummy-key', 'secretAccessKey': 'dummy-secret', 'sessionToken': 'dummy-session',
        'expiration': int((time.time() + 3600) * 1000), 'sso_account_id': '111222333444',
        'sso_role_name': 'ReadOnlyAccess', 'sso_start_url': 'https://example.awsapps.com/start',
        'sso_region': 'us-east-1'}, 'us-west-2')
    session = boto3.Session(profile_name='staging-admin')
    credentials = session.get_credentials()
    assert credentials.method == 'shared-credentials-file'
    assert credentials.get_frozen_credentials().access_key == 'dummy-key'
    assert session.client('rds')._request_signer._credentials.method == 'shared-credentials-file'


def test_legacy_managed_profile_migrates_before_resource_session(tmp_path, monkeypatch):
    import configparser
    from aws_auth.aws_session import resolve_profile
    credentials_path = tmp_path / 'credentials'
    config_path = tmp_path / 'config'
    config_path.write_text('')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials_path))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config_path))
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    original = configparser.ConfigParser()
    original['staging-admin'] = {
        'aws_access_key_id': 'dummy-key', 'aws_secret_access_key': 'dummy-secret',
        'aws_session_token': 'dummy-session', 'expiration': '2099-01-01T00:00:00Z',
        'region': 'us-west-2', 'sso_account_id': '111222333444',
        'sso_role_name': 'ReadOnlyAccess', 'sso_start_url': 'https://example.awsapps.com/start',
        'sso_region': 'us-east-1'}
    original['default'] = {'aws_access_key_id': 'dummy-default', 'aws_secret_access_key': 'dummy-secret'}
    with credentials_path.open('w') as stream:
        original.write(stream)
    profile = resolve_profile('staging-admin')
    session = boto3.Session(profile_name=profile)
    assert session.get_credentials().method == 'shared-credentials-file'
    assert session.get_credentials().get_frozen_credentials().access_key == 'dummy-key'
    migrated = configparser.ConfigParser()
    migrated.read(credentials_path)
    assert dict(migrated['default']) == dict(original['default'])
    for key in ('sso_account_id', 'sso_role_name', 'sso_start_url', 'sso_region'):
        assert key not in migrated['staging-admin']
        assert migrated['staging-admin']['aws_auth_' + key] == original['staging-admin'][key]
    assert migrated['staging-admin']['expiration'] == original['staging-admin']['expiration']
    before = credentials_path.read_bytes()
    resolve_profile('staging-admin')
    assert credentials_path.read_bytes() == before


def test_native_sso_only_profile_is_not_rewritten(tmp_path, monkeypatch):
    credentials_path = tmp_path / 'credentials'
    credentials_path.write_text('[dev-readonly]\nsso_start_url = https://example.awsapps.com/start\n'
                                'sso_region = us-east-1\nsso_account_id = 111222333444\n'
                                'sso_role_name = ReadOnlyAccess\n')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials_path))
    manager = CredentialsManager()
    before = credentials_path.read_bytes()
    manager.migrate_legacy_sso_metadata('dev-readonly')
    assert credentials_path.read_bytes() == before
