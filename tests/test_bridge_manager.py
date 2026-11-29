"""Automatic bridge selection stays scoped and works without interactive input."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from aws_auth.bridge_manager import BridgeManager
from aws_auth.cli import create_parser
from aws_auth.resource_cli import run_resource_command


TARGET = "i-0123456789abcdef0"
OTHER = "i-0123456789abcdef1"


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    session = MagicMock()
    clients = {name: MagicMock() for name in ("sts", "ec2", "ssm")}
    session.client.side_effect = lambda service, **kwargs: clients[service]
    clients["sts"].get_caller_identity.return_value = {"Account": "111222333444"}
    clients["ssm"].describe_instance_information.side_effect = lambda **kwargs: {
        "InstanceInformationList": [{"InstanceId": kwargs["Filters"][0]["Values"][0],
                                     "PingStatus": "Online", "AgentVersion": "3.1.1374.0"}]}
    clients["ec2"].get_paginator.return_value.paginate.return_value = [
        {"Reservations": []}, {"Reservations": [{"Instances": [
            {"InstanceId": TARGET, "VpcId": "vpc-example", "Tags": [{"Key": "Name", "Value": "staging-bridge"}]}]}]}]
    manager = BridgeManager(session, "us-east-1")
    database = {"identifier": "staging-db", "kind": "cluster"}
    return manager, clients, database


def test_explicit_bridge_needs_no_discovery_permissions(bridge):
    manager, clients, db = bridge
    assert manager.select(db, explicit=TARGET) == TARGET
    for client in clients.values():
        assert not client.mock_calls
    assert not os.path.exists(manager.path)


def test_auto_bridge_paginated_discovery_and_reuse(bridge):
    manager, clients, db = bridge
    assert manager.select(db) == TARGET
    clients["ec2"].get_paginator.return_value.paginate.assert_called_once_with(Filters=[
        {"Name": "instance-state-name", "Values": ["running"]}])
    assert manager.select(db) == TARGET
    assert clients["ec2"].get_paginator.call_count == 1
    if os.name != "nt":
        assert os.stat(manager.path).st_mode & 0o777 == 0o600
        assert os.stat(os.path.dirname(manager.path)).st_mode & 0o777 == 0o700


def test_remember_is_scoped_by_account_region_kind_and_database(bridge):
    manager, clients, db = bridge
    manager.select(db, explicit=TARGET, remember=True)
    manager.select(dict(db, identifier="dev-db"), explicit=OTHER, remember=True)
    manager.select(dict(db, kind="instance"), explicit=OTHER, remember=True)
    manager.region = "us-west-2"
    manager.select(db, explicit=OTHER, remember=True)
    clients["sts"].get_caller_identity.return_value = {"Account": "555666777888"}
    manager.select(db, explicit=OTHER, remember=True)
    with open(manager.path) as handle:
        assert len(json.load(handle)) == 5
    manager.region = "us-east-1"
    clients["sts"].get_caller_identity.return_value = {"Account": "111222333444"}
    assert manager.select(db) == TARGET


@pytest.mark.parametrize("status,version", [("ConnectionLost", "3.3.0.0"), ("Online", "3.1.100.0"),
                                            ("Online", "invalid")])
def test_stale_bridge_rediscovers_but_rejects_unavailable_nodes(bridge, status, version):
    manager, clients, db = bridge
    manager.select(db, explicit=TARGET, remember=True)
    clients["ssm"].describe_instance_information.side_effect = None
    clients["ssm"].describe_instance_information.return_value = {"InstanceInformationList": [
        {"InstanceId": TARGET, "PingStatus": status, "AgentVersion": version}]}
    with pytest.raises(ValueError, match="No running EC2"):
        manager.select(db)
    clients["ec2"].get_paginator.assert_called_once()


def test_multiple_untagged_bridges_are_selected_without_prompt(bridge):
    manager, clients, db = bridge
    manager.select(db, explicit=TARGET, remember=True)
    clients["ec2"].get_paginator.return_value.paginate.return_value = [{"Reservations": [{
        "Instances": [{"InstanceId": TARGET}, {"InstanceId": OTHER}]}]}]
    with patch("aws_auth.bridge_manager.secrets.choice", return_value=OTHER) as choice, \
         patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
        assert manager.select(db, choose=True) == OTHER
        choice.assert_called_once_with([TARGET, OTHER])
    assert manager.select(db) == OTHER


def test_no_eligible_bridges_gives_explicit_fallback(bridge):
    manager, clients, db = bridge
    clients["ssm"].describe_instance_information.side_effect = None
    clients["ssm"].describe_instance_information.return_value = {"InstanceInformationList": []}
    with pytest.raises(ValueError, match="No running EC2"):
        manager.select(db)
    with pytest.raises(ValueError, match="Cannot remember"):
        manager.select(db, explicit=TARGET, remember=True)
    assert not os.path.exists(manager.path)


def test_offline_saved_bridge_is_replaced_by_available_instance(bridge):
    manager, clients, db = bridge
    manager.select(db, explicit=TARGET, remember=True)
    clients["ec2"].get_paginator.return_value.paginate.return_value = [{"Reservations": [{
        "Instances": [{"InstanceId": TARGET}, {"InstanceId": OTHER}]}]}]
    clients["ssm"].describe_instance_information.side_effect = lambda **kwargs: {
        "InstanceInformationList": [{"InstanceId": OTHER, "PingStatus": "Online", "AgentVersion": "3.3.0.0"}]
        if kwargs["Filters"][0]["Values"] == [OTHER] else []}
    assert manager.select(db) == OTHER
    assert manager.select(db) == OTHER


def test_failed_atomic_write_preserves_saved_bridge(bridge):
    manager, _, db = bridge
    manager.select(db, explicit=TARGET, remember=True)
    with patch("aws_auth.bridge_manager.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            manager.select(db, explicit=OTHER, remember=True)
    assert manager.select(db) == TARGET
    assert sorted(os.listdir(os.path.dirname(manager.path))) == ["rds_bridges.json", "rds_bridges.json.lock"]


def test_cli_connect_uses_saved_bridge_and_database_port():
    args = create_parser().parse_args(["rds", "connect", "staging-db", "--profile", "staging-admin"])
    with patch("aws_auth.resource_cli.ensure_profile_credentials"), \
         patch("aws_auth.resource_cli.RDSManager") as factory, \
         patch("aws_auth.resource_cli.BridgeManager") as bridges, \
         patch("aws_auth.resource_cli.TunnelManager") as tunnels:
        factory.return_value.connection.return_value = {"endpoint": "db.example.com", "port": 5432, "kind": "cluster"}
        bridges.return_value.select.return_value = TARGET
        tunnels.return_value.start.return_value = 0
        assert run_resource_command(args) == 0
        tunnels.return_value.start.assert_called_once_with(TARGET, "db.example.com", 5432, 5432)
