"""Terminal-profile selection and noninteractive resource regressions."""

from unittest.mock import MagicMock, patch

import pytest

from aws_auth.cli import main
from aws_auth.credential_service import ensure_profile_credentials


def test_expired_shell_profile_explains_newer_saved_login(monkeypatch):
    monkeypatch.setenv('AWS_PROFILE', 'dev-readonly')
    with patch('aws_auth.credential_service.CredentialsManager') as factory, \
         patch('aws_auth.credential_service.get_caller_identity', return_value=None):
        manager = factory.return_value
        manager.get_unmasked_profile_credentials.return_value = {
            'aws_access_key_id': 'dummy-key', 'aws_secret_access_key': 'dummy-secret',
            'aws_session_token': 'dummy-session'}
        manager.get_current_profile.return_value = 'staging-admin'
        with pytest.raises(ValueError) as error:
            ensure_profile_credentials('dev-readonly')
        assert 'AWS_PROFILE' in str(error.value)
        assert 'staging-admin' in str(error.value)
        assert '--profile' in str(error.value)
        manager.write_credentials.assert_not_called()
        manager.set_current_profile.assert_not_called()
        assert __import__('os').environ['AWS_PROFILE'] == 'dev-readonly'


@pytest.mark.parametrize('flag,manager_name', [('--list-eks', 'EKSManager'), ('--list-ec2', 'EC2Manager')])
def test_no_auth_never_opens_login_when_credentials_missing(flag, manager_name, capsys):
    with patch('sys.argv', ['aws-auth', flag, 'dev-readonly', '--no-auth', '--json']), \
         patch('aws_auth.cli.CredentialsManager'), \
         patch('aws_auth.cli.ProfileManager') as profiles, \
         patch('aws_auth.cli.AuthManager') as auth, \
         patch('aws_auth.cli.' + manager_name, side_effect=ValueError('Credentials require login')):
        profiles.return_value.credentials_manager.get_profile_info.return_value = None
        with pytest.raises(SystemExit) as result:
            main()
        assert result.value.code == 1
        auth.assert_not_called()
    assert 'Credentials require login' in capsys.readouterr().out


@pytest.mark.parametrize('module_name,class_name', [('ec2_manager', 'EC2Manager'), ('eks_manager', 'EKSManager')])
def test_expired_managed_profile_fails_before_resource_client_creation(module_name, class_name):
    import importlib
    module = importlib.import_module('aws_auth.' + module_name)
    with patch('aws_auth.aws_session.resolve_profile', return_value='dev-readonly'), \
         patch('aws_auth.aws_session.CredentialsManager') as factory, \
         patch('aws_auth.credential_service.ensure_profile_credentials', side_effect=ValueError('Login required')) as ensure, \
         patch.object(module.boto3, 'Session') as session:
        factory.return_value.get_unmasked_profile_credentials.return_value = {'aws_access_key_id': 'dummy-key'}
        with pytest.raises(ValueError, match='Login required'):
            getattr(module, class_name)('dev-readonly')
        ensure.assert_called_once_with('dev-readonly')
        session.assert_not_called()


def test_native_sdk_profiles_do_not_require_aws_auth_metadata():
    from aws_auth.aws_session import prepare_managed_profile
    with patch('aws_auth.aws_session.resolve_profile', return_value='dev-readonly'), \
         patch('aws_auth.aws_session.CredentialsManager') as factory, \
         patch('aws_auth.credential_service.ensure_profile_credentials') as ensure:
        factory.return_value.get_unmasked_profile_credentials.return_value = None
        assert prepare_managed_profile('dev-readonly') == 'dev-readonly'
        ensure.assert_not_called()


def test_explicit_profile_does_not_inherit_expired_shell_selection(monkeypatch):
    from aws_auth.aws_session import resolve_profile
    monkeypatch.setenv('AWS_PROFILE', 'dev-readonly')
    with patch('aws_auth.aws_session.CredentialsManager') as factory:
        factory.return_value.get_unmasked_profile_credentials.return_value = None
        assert resolve_profile('staging-admin') == 'staging-admin'
    assert __import__('os').environ['AWS_PROFILE'] == 'dev-readonly'
