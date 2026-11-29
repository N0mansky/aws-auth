"""Discover Aurora/RDS endpoints and prepare private database connections."""

from typing import Optional

import boto3

from .aws_session import CLIENT_CONFIG, resolve_profile, resolve_region


class RDSManager:
    def __init__(self, profile_name: Optional[str] = None, region: Optional[str] = None):
        self.profile_name = resolve_profile(profile_name)
        self.session = boto3.Session(profile_name=self.profile_name)
        self.region = resolve_region(region, self.session)
        self.client = self.session.client("rds", region_name=self.region, config=CLIENT_CONFIG)

    def list_databases(self):
        databases = []
        for page in self.client.get_paginator("describe_db_clusters").paginate():
            for cluster in page.get("DBClusters", []):
                databases.append({
                    "identifier": cluster["DBClusterIdentifier"], "kind": "cluster",
                    "engine": cluster["Engine"], "status": cluster["Status"],
                    "endpoint": cluster.get("Endpoint"), "reader_endpoint": cluster.get("ReaderEndpoint"),
                    "port": cluster.get("Port"), "iam_auth": cluster.get("IAMDatabaseAuthenticationEnabled", False),
                    "security_groups": [g["VpcSecurityGroupId"] for g in cluster.get("VpcSecurityGroups", [])],
                })
        for page in self.client.get_paginator("describe_db_instances").paginate():
            for instance in page.get("DBInstances", []):
                # Cluster members are represented by their stable cluster endpoints.
                if instance.get("DBClusterIdentifier"):
                    continue
                endpoint = instance.get("Endpoint", {})
                databases.append({
                    "identifier": instance["DBInstanceIdentifier"], "kind": "instance",
                    "engine": instance["Engine"], "status": instance["DBInstanceStatus"],
                    "endpoint": endpoint.get("Address"), "reader_endpoint": None,
                    "port": endpoint.get("Port"), "iam_auth": instance.get("IAMDatabaseAuthenticationEnabled", False),
                    "vpc_id": instance.get("DBSubnetGroup", {}).get("VpcId"),
                    "security_groups": [g["VpcSecurityGroupId"] for g in instance.get("VpcSecurityGroups", [])],
                })
        return sorted(databases, key=lambda db: (db["identifier"], db["kind"]))

    def connection(self, identifier: str, reader: bool = False, kind: Optional[str] = None):
        matches = [db for db in self.list_databases() if db["identifier"] == identifier
                   and (kind is None or db["kind"] == kind)]
        if len(matches) != 1:
            raise ValueError("Database not found or ambiguous; specify --kind cluster or instance")
        db = matches[0]
        endpoint = db["reader_endpoint"] if reader else db["endpoint"]
        if not endpoint or not db["port"]:
            raise ValueError("Requested database endpoint is not available")
        return dict(db, endpoint=endpoint)

    def auth_token(self, database, username: str):
        if not database["iam_auth"]:
            raise ValueError("IAM database authentication is not enabled for this database")
        if not username.strip():
            raise ValueError("Database username is required")
        return self.client.generate_db_auth_token(
            DBHostname=database["endpoint"], Port=database["port"],
            DBUsername=username, Region=self.region,
        )
