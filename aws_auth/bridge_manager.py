"""Select an available EC2 SSM bridge and remember database-specific selections."""

import json
import os
import secrets
import tempfile

from .aws_session import CLIENT_CONFIG
from .file_lock import credential_lock


class BridgeManager:
    def __init__(self, session, region):
        self.session = session
        self.region = region
        self.path = os.path.expanduser("~/.aws-auth/rds_bridges.json")

    def _client(self, service):
        return self.session.client(service, region_name=self.region, config=CLIENT_CONFIG)

    def _key(self, database):
        account = self._client("sts").get_caller_identity()["Account"]
        return json.dumps([account, self.region, database["kind"], database["identifier"]])

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("Invalid saved bridge configuration")
            return data
        except FileNotFoundError:
            return {}

    def _save(self, key, target):
        with credential_lock(self.path):
            data = self._load()
            data[key] = target
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                                 dir=os.path.dirname(self.path), delete=False) as handle:
                    temporary = handle.name
                    json.dump(data, handle)
                os.replace(temporary, self.path)
            finally:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)

    def _ready(self, target):
        nodes = self._client("ssm").describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [target]}]).get("InstanceInformationList", [])
        for node in nodes:
            try:
                version = tuple(int(part) for part in node.get("AgentVersion", "0").split("."))
            except ValueError:
                continue
            if node.get("InstanceId") == target and node.get("PingStatus") == "Online" and version >= (3, 1, 1374, 0):
                return True
        return False

    def select(self, database, explicit=None, remember=False, choose=False):
        # Explicit targets retain the original minimal-permission connection path.
        if explicit and not remember:
            return explicit
        key = self._key(database)
        if explicit:
            if not self._ready(explicit):
                raise ValueError("Cannot remember bridge: SSM target must be online with agent >= 3.1.1374.0")
            self._save(key, explicit)
            return explicit
        saved = self._load().get(key)
        if saved and not choose:
            if self._ready(saved):
                print(f"Using saved SSM bridge {saved}.", flush=True)
                return saved
            print("Saved SSM bridge is unavailable; finding another running EC2 instance.", flush=True)
        candidates = []
        pages = self._client("ec2").get_paginator("describe_instances").paginate(Filters=[
            {"Name": "instance-state-name", "Values": ["running"]},
        ])
        for page in pages:
            for reservation in page.get("Reservations", []):
                for instance in reservation.get("Instances", []):
                    target = instance["InstanceId"]
                    if self._ready(target):
                        candidates.append(target)
        if not candidates:
            raise ValueError("No running EC2 instances with an online SSM agent >= 3.1.1374.0 found; pass --via INSTANCE_ID")
        target = secrets.choice(candidates)
        self._save(key, target)
        print(f"Remembered SSM bridge {target} for this database. Network reachability must be configured separately.", flush=True)
        return target
