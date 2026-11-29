"""AWS discovery and private connectivity regressions; no live AWS calls."""

import json
import socket
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from aws_auth.cli import create_parser
from aws_auth.diagnostics import diagnose
from aws_auth.ec2_manager import EC2Manager
from aws_auth.eks_manager import EKSManager
from aws_auth.rds_manager import RDSManager
from aws_auth.resource_cli import run_resource_command
from aws_auth.tunnel_manager import TunnelManager, port_available


@pytest.fixture
def database():
    return {"DBClusterIdentifier": "staging-db", "Engine": "aurora-postgresql", "Status": "available",
            "Endpoint": "writer.example.com", "ReaderEndpoint": "reader.example.com", "Port": 5432,
            "IAMDatabaseAuthenticationEnabled": True}


@pytest.fixture
def rds(database):
    with patch('aws_auth.rds_manager.boto3.Session') as factory:
        session = factory.return_value
        session.region_name = 'us-west-2'
        client = session.client.return_value
        paginators = {name: MagicMock() for name in ('describe_db_clusters', 'describe_db_instances')}
        paginators['describe_db_clusters'].paginate.return_value = [{"DBClusters": []}, {"DBClusters": [database]}]
        paginators['describe_db_instances'].paginate.return_value = [{"DBInstances": [
            {"DBInstanceIdentifier": "member", "DBClusterIdentifier": "staging-db"},
            {"DBInstanceIdentifier": "dev-db", "Engine": "mysql", "DBInstanceStatus": "available",
             "Endpoint": {"Address": "mysql.example.com", "Port": 3306}, "DBSubnetGroup": {"VpcId": "vpc-example"}}
        ]}]
        client.get_paginator.side_effect = paginators.__getitem__
        yield RDSManager('staging-admin', 'us-west-2'), client


def test_rds_all_pages_and_cluster_deduplication(rds):
    manager, _ = rds
    databases = manager.list_databases()
    assert [db['identifier'] for db in databases] == ['dev-db', 'staging-db']
    assert databases[0]['vpc_id'] == 'vpc-example'
    assert databases[1]['iam_auth']


def test_reader_endpoint_and_auth_signing(rds):
    manager, client = rds
    db = manager.connection('staging-db', reader=True)
    assert db['endpoint'] == 'reader.example.com'
    manager.auth_token(db, 'db_user')
    client.generate_db_auth_token.assert_called_once_with(
        DBHostname='reader.example.com', Port=5432, DBUsername='db_user', Region='us-west-2')


def test_unavailable_or_missing_endpoint(rds):
    manager, _ = rds
    with pytest.raises(ValueError, match='not found'):
        manager.connection('missing')
    with pytest.raises(ValueError, match='not available'):
        manager.connection('dev-db', reader=True)
    with pytest.raises(ValueError, match='not enabled'):
        manager.auth_token(manager.connection('dev-db'), 'db_user')


def test_ambiguous_database_requires_kind(rds):
    manager, _ = rds
    rows = [{'identifier': 'same', 'kind': kind, 'endpoint': 'db.example.com', 'port': 5432,
             'reader_endpoint': None} for kind in ('cluster', 'instance')]
    with patch.object(manager, 'list_databases', return_value=rows):
        with pytest.raises(ValueError, match='ambiguous'):
            manager.connection('same')
        assert manager.connection('same', kind='cluster')['kind'] == 'cluster'


def test_tunnel_passes_explicit_profile_region_and_json():
    command = TunnelManager('staging-admin', 'us-west-2').command(
        'i-0123456789abcdef0', 'db.example.com', 5432, 15432)
    assert command[-2:] == ['--profile', 'staging-admin']
    assert command[command.index('--region') + 1] == 'us-west-2'
    assert json.loads(command[command.index('--parameters') + 1]) == {
        'host': ['db.example.com'], 'portNumber': ['5432'], 'localPortNumber': ['15432']}


@pytest.mark.parametrize('target,host,remote,local', [
    ('bad', 'db.example.com', 5432, 15432),
    ('i-0123456789abcdef0', 'db.example.com; echo bad', 5432, 15432),
    ('i-0123456789abcdef0', 'db.example.com', 0, 15432),
    ('i-0123456789abcdef0', 'db.example.com', 5432, 65536),
])
def test_tunnel_rejects_invalid_input(target, host, remote, local):
    with pytest.raises(ValueError):
        TunnelManager('staging-admin', 'us-west-2').command(target, host, remote, local)


def test_port_conflict_detected():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        assert not port_available(listener.getsockname()[1])


@patch('aws_auth.tunnel_manager.shutil.which', return_value=None)
def test_missing_plugin_does_not_spawn(which):
    with patch('aws_auth.tunnel_manager.subprocess.Popen') as process:
        with pytest.raises(ValueError, match='Required executable'):
            TunnelManager('staging-admin', 'us-west-2').start('i-0123456789abcdef0', 'db.example.com', 5432, 15432)
        process.assert_not_called()


@patch('aws_auth.tunnel_manager.port_available', return_value=True)
@patch('aws_auth.tunnel_manager.shutil.which', return_value='/example/tool')
def test_tunnel_interrupt_cleans_process_group(which, port):
    with patch('aws_auth.tunnel_manager.subprocess.Popen') as factory, \
         patch('aws_auth.tunnel_manager.os.killpg', create=True) as kill, \
         patch('aws_auth.tunnel_manager.os.name', 'posix'):
        process = factory.return_value
        process.wait.side_effect = [KeyboardInterrupt, 0]
        process.poll.return_value = None
        assert TunnelManager('staging-admin', 'us-west-2').start(
            'i-0123456789abcdef0', 'db.example.com', 5432, 15432) == 130
        kill.assert_called_once()
        assert factory.call_args.kwargs['start_new_session']


def test_ec2_paginates():
    with patch('aws_auth.ec2_manager.boto3.Session') as factory:
        client = factory.return_value.client.return_value
        client.get_paginator.return_value.paginate.return_value = [
            {'Reservations': [{'Instances': [{'name': 'second'}]}]},
            {'Reservations': [{'Instances': [{'name': 'first'}]}]}]
        manager = EC2Manager('staging-admin')
        with patch.object(manager, '_format_instance_info', side_effect=lambda row: dict(row, state='running')):
            assert [row['name'] for row in manager.list_instances()] == ['first', 'second']
        factory.assert_called_once_with(profile_name='staging-admin')


def test_eks_paginates_and_retains_partial_failures():
    with patch('aws_auth.eks_manager.boto3.Session') as factory:
        client = factory.return_value.client.return_value
        client.get_paginator.return_value.paginate.return_value = [{'clusters': ['a']}, {'clusters': ['b']}]
        client.describe_cluster.side_effect = lambda name: {'cluster': {'name': name}}
        manager = EKSManager('staging-admin')
        with patch.object(manager, '_format_cluster_info', side_effect=lambda row: dict(row, status='ACTIVE')):
            assert [row['name'] for row in manager.list_clusters()] == ['a', 'b']
        client.describe_cluster.side_effect = RuntimeError('Denied')
        assert [row['status'] for row in manager.list_clusters()] == ['unknown', 'unknown']


@pytest.mark.parametrize('version,online,expected', [('3.1.1374.0', 'Online', True),
    ('3.1.1373.0', 'Online', False), ('3.3.40.0', 'ConnectionLost', False)])
def test_doctor_agent_prerequisites(version, online, expected):
    with patch('aws_auth.diagnostics.boto3.Session') as factory, \
         patch('aws_auth.diagnostics.shutil.which', return_value='/example/tool'):
        client = factory.return_value.client.return_value
        client.get_caller_identity.return_value = {'Account': '111222333444', 'Arn': 'example'}
        client.describe_instance_information.return_value = {'InstanceInformationList': [
            {'AgentVersion': version, 'PingStatus': online}]}
        result = diagnose('staging-admin', 'us-west-2', 'i-0123456789abcdef0')
        assert result['success'] is expected
        assert 'must be verified' in result['network_note']


def test_resource_parser_accepts_options_after_subcommand():
    args = create_parser().parse_args(['rds', 'connect', 'staging-db', '--profile', 'staging-admin',
        '--region=us-west-2', '--via', 'i-0123456789abcdef0', '--local-port', '15432'])
    assert args.region == 'us-west-2'
    assert args.profile == 'staging-admin'
    assert args.local_port == 15432


def test_exec_drops_inherited_keys(monkeypatch):
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'dummy-key')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'dummy-secret')
    args = create_parser().parse_args(['exec', '--profile', 'staging-admin', '--', 'example-command', 'arg'])
    with patch('aws_auth.resource_cli.ensure_profile_credentials'), \
         patch('aws_auth.resource_cli.subprocess.run') as run:
        run.return_value.returncode = 7
        assert run_resource_command(args) == 7
        assert run.call_args.args[0] == ['example-command', 'arg']
        env = run.call_args.kwargs['env']
        assert env['AWS_PROFILE'] == 'staging-admin'
        assert 'AWS_ACCESS_KEY_ID' not in env and 'AWS_SECRET_ACCESS_KEY' not in env
    assert 'AWS_ACCESS_KEY_ID' in __import__('os').environ


def test_json_errors_do_not_mix_with_prompts(capsys):
    args = create_parser().parse_args(['rds', 'list', '--profile', 'staging-admin', '--json'])
    with patch('aws_auth.resource_cli.ensure_profile_credentials', side_effect=ValueError('Login required')):
        assert run_resource_command(args) == 1
    assert json.loads(capsys.readouterr().out)['success'] is False


@pytest.mark.parametrize('json_output', [False, True])
def test_rds_list_table_and_json(rds, capsys, json_output):
    manager, _ = rds
    argv = ['rds', 'list', '--profile', 'staging-admin']
    if json_output:
        argv.append('--json')
    with patch('aws_auth.resource_cli.ensure_profile_credentials'), \
         patch('aws_auth.resource_cli.RDSManager', return_value=manager):
        assert run_resource_command(create_parser().parse_args(argv)) == 0
    output = capsys.readouterr().out
    if json_output:
        assert json.loads(output)['databases'] == manager.list_databases()
    else:
        assert 'RDS Databases in us-west-2 (2 databases)' in output
        for label in ('Identifier', 'Kind', 'Engine', 'Status', 'Endpoint', 'Port', 'IAM Auth'):
            assert label in output
        assert 'writer.example.com' in output and 'mysql.example.com' in output
        lines = [line for line in output.splitlines() if line.startswith(('|', '+'))]
        assert len({len(line) for line in lines}) == 1
        assert '| 1 ' in output and '| 2 ' in output


def test_rds_table_empty_and_missing_endpoint(capsys):
    from aws_auth.user_interface import UserInterface

    UserInterface.display_rds_databases([], 'us-east-1')
    assert 'No RDS databases found in region us-east-1.' in capsys.readouterr().out
    endpoint = 'staging-' + 'a' * 80 + '.example.com'
    UserInterface.display_rds_databases([
        dict(identifier='staging-db', kind='cluster', engine='aurora-postgresql', status='creating'),
        dict(identifier='dev-db', kind='instance', engine='mysql', status='available',
             endpoint=endpoint, port=3306, iam_auth=True),
    ], 'us-east-1')
    output = capsys.readouterr().out
    assert endpoint in output
    assert '| -' in output and 'Yes' in output and 'No' in output


@patch('aws_auth.tunnel_manager.port_available', return_value=True)
@patch('aws_auth.tunnel_manager.shutil.which', return_value='/example/tool')
def test_windows_tunnel_interrupt_uses_ctrl_break(which, port):
    with patch('aws_auth.tunnel_manager.subprocess.Popen') as factory, \
         patch('aws_auth.tunnel_manager.os.name', 'nt'), \
         patch('aws_auth.tunnel_manager.subprocess.CREATE_NEW_PROCESS_GROUP', 512, create=True), \
         patch('aws_auth.tunnel_manager.signal.CTRL_BREAK_EVENT', 1, create=True):
        process = factory.return_value
        process.wait.side_effect = [KeyboardInterrupt, 0]
        process.poll.return_value = None
        assert TunnelManager('staging-admin', 'us-west-2').start(
            'i-0123456789abcdef0', 'db.example.com', 5432, 15432) == 130
        process.send_signal.assert_called_once_with(1)
        assert factory.call_args.kwargs['creationflags'] == 512


def test_rds_cli_connect_uses_selected_endpoint(rds, capsys):
    manager, _ = rds
    args = create_parser().parse_args(['rds', 'connect', 'staging-db', '--profile', 'staging-admin',
        '--region', 'us-west-2', '--reader', '--via', 'i-0123456789abcdef0', '--local-port', '15432'])
    with patch('aws_auth.resource_cli.RDSManager', return_value=manager), \
         patch('aws_auth.resource_cli.ensure_profile_credentials'), \
         patch('aws_auth.resource_cli.TunnelManager') as tunnel:
        tunnel.return_value.start.return_value = 0
        assert run_resource_command(args) == 0
        tunnel.return_value.start.assert_called_once_with(
            'i-0123456789abcdef0', 'reader.example.com', 5432, 15432)
    assert 'TLS hostname verification' in capsys.readouterr().out


def test_doctor_reports_denied_identity_without_crashing():
    with patch('aws_auth.diagnostics.boto3.Session') as factory, \
         patch('aws_auth.diagnostics.shutil.which', return_value=None):
        factory.return_value.client.return_value.get_caller_identity.side_effect = RuntimeError('Denied')
        result = diagnose('dev-readonly', 'us-west-2')
        assert not result['success']
        assert result['checks'][-1]['detail'] == 'Denied'


def test_region_resolution_preserves_explicit_and_profile_defaults(monkeypatch):
    from aws_auth.aws_session import resolve_region
    session = MagicMock(region_name='us-west-2')
    monkeypatch.delenv('AWS_REGION', raising=False)
    monkeypatch.delenv('AWS_DEFAULT_REGION', raising=False)
    assert resolve_region(None, session) == 'us-west-2'
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    assert resolve_region(None, session) == 'us-east-1'
    assert resolve_region('us-west-2', session) == 'us-west-2'


def test_shell_resource_commands_preserve_terminal_profile(tmp_path):
    import os
    import shlex
    import shutil
    from pathlib import Path
    bash = shutil.which('bash')
    if not bash:
        pytest.skip('Bash is not installed')
    home = tmp_path / 'home'
    (home / '.aws-auth').mkdir(parents=True)
    (home / '.aws-auth' / 'current_profile').write_text('production-app-admin\n')
    executable = tmp_path / 'fake-aws-auth'
    executable.write_text('#!/bin/sh\nexit 0\n')
    executable.chmod(0o700)
    installer = (Path(__file__).parents[1] / 'install.sh').read_text()
    wrapper = installer.split("WRAPPER_BLOCK='", 1)[1].split("# <<< aws-auth shell wrapper <<<'", 1)[0]
    wrapper = wrapper.replace('/usr/local/bin/aws-auth', shlex.quote(str(executable)))
    env = dict(os.environ, HOME=str(home), AWS_PROFILE='staging-admin')
    result = subprocess.run([bash, '-c', wrapper + '\naws-auth rds list\nprintf "%s" "$AWS_PROFILE"'],
                            env=env, capture_output=True, text=True, check=True)
    assert result.stdout == 'staging-admin'


@pytest.mark.parametrize('reader,host', [(False, 'writer.example.com'), (True, 'reader.example.com')])
def test_agent_token_output_needs_no_tunnel_or_database_shell(rds, reader, host, capsys):
    manager, client = rds
    client.generate_db_auth_token.return_value = 'example-iam-token'
    arguments = ['--non-interactive', 'rds', 'token', 'staging-db', '--profile', 'dev-readonly',
                 '--username', 'agent_reader', '--json']
    if reader:
        arguments.append('--reader')
    args = create_parser().parse_args(arguments)
    with patch('aws_auth.resource_cli.ensure_profile_credentials') as renew, \
         patch('aws_auth.resource_cli.RDSManager', return_value=manager), \
         patch('aws_auth.resource_cli.BridgeManager') as bridges, \
         patch('aws_auth.resource_cli.TunnelManager') as tunnels, \
         patch('aws_auth.resource_cli.connect_postgres') as shell, \
         patch('aws_auth.resource_cli.root_certificate') as certificate, \
         patch('aws_auth.resource_cli.subprocess.run') as process:
        assert run_resource_command(args) == 0
        renew.assert_called_once_with('dev-readonly')
        for unused in (bridges, tunnels, shell, certificate, process):
            unused.assert_not_called()
    output = capsys.readouterr()
    assert json.loads(output.out) == {'token': 'example-iam-token'}
    assert output.err == ''
    client.generate_db_auth_token.assert_called_once_with(
        DBHostname=host, Port=5432, DBUsername='agent_reader', Region='us-west-2')
