# Private Aurora and RDS access

`aws-auth` supports three database workflows: tokens for clients with existing network access, SSM plus an interactive IAM-authenticated PostgreSQL shell for DevOps, and SSM plus a token file for an agent's own database driver. It uses existing infrastructure and never provisions an EC2 bridge, changes security groups, or makes a database public.

## Prerequisites

- A named AWS profile with current credentials. New interactive logins save account/role metadata so expired credentials can be renewed without browser prompts while the SSO session permits it.
- Client VPN or another network path from the database client to the private endpoint, including DNS resolution, routing, and permitted database-port traffic.
- An IAM-enabled database and SQL user, a database driver, and the AWS RDS CA bundle for verified TLS. AWS SSO credentials alone do not grant SQL access.

Only the SSM fallback additionally requires:

- AWS CLI and the Session Manager plugin on the local machine; `psql` for optional PostgreSQL helpers.
- An SSM-managed EC2 instance with agent version **3.1.1374.0 or later**, online in the selected account and region. Its instance role and outbound connectivity must support Systems Manager.
- The bridge must resolve the database endpoint and reach its port through the VPC network. The database security group should permit the bridge's security group on the database port. Routing, network ACLs, and bridge egress must also allow the connection. A tunnel-only client may use password authentication if IAM login is not configured.

The instance can be in the same VPC or another connected network. Same-VPC placement alone does not establish reachability.

Role-renewal metadata uses application-specific `aws_auth_sso_*` keys in the shared credentials file. Reserved `sso_*` keys would make the AWS SDK select its native SSO provider and look for a separate AWS CLI token cache. Affected profiles from the initial implementation are migrated automatically when selected for resource or identity operations; saved keys and expiration remain unchanged. Native SSO-only profiles are not migrated.

## Commands

### Agents and database clients over VPN

Connect the machine running the agent's database client to Client VPN first, or run it inside a reachable VPC network. Then discover the private endpoint and generate a token for the client's driver:

```bash
aws-auth rds list --profile dev-readonly --region us-east-1 --json
aws-auth rds token staging-db --profile dev-readonly --region us-east-1 --reader --username agent_reader --json
```

The token command emits `{"token": "..."}`. Capture it inside the database client process and use it as the driver's password. The client chooses the PostgreSQL database name; the IAM token identifies the endpoint, port, and SQL user. This path starts neither an interactive shell nor an SSM tunnel, and requires no `psql`, AWS CLI, Session Manager plugin, or EC2 discovery permissions. It does not connect the VPN or test database reachability.

For example, a Python client with `psycopg` installed and an existing AWS RDS CA bundle can capture the token without putting it in the agent conversation:

```python
import json
import subprocess

import psycopg  # Dependency of your database client, not of aws-auth.

common = ["--profile", "dev-readonly", "--region", "us-east-1", "--json"]

def invoke(*arguments):
    result = subprocess.run(
        ["aws-auth", "rds", *arguments, *common],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)

databases = invoke("list")["databases"]
database = next(db for db in databases
                if db["identifier"] == "staging-db" and db["kind"] == "cluster")
host = database["reader_endpoint"]
if not host:
    raise RuntimeError("Reader endpoint is unavailable")

# Generate immediately before opening each new connection. Never print the token.
token = invoke("token", "staging-db", "--kind", "cluster",
               "--reader", "--username", "agent_reader")["token"]
with psycopg.connect(
    host=host, port=database["port"], dbname="appdb", user="agent_reader",
    password=token, sslmode="verify-full", sslrootcert="/path/to/rds-ca-bundle.pem",
    connect_timeout=15,
) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), current_user")
        rows = cursor.fetchall()  # Return only task-relevant results to the agent.
```

Provide the real CA bundle path in the client. Token generation does not download a certificate. Driver examples are integration guidance and are not executed against a live database by the test suite. For an existing driver or database tool, use the same token-provider pattern rather than launching psql. Regenerate tokens when opening connections after expiry; tokens last 15 minutes for login, while established sessions continue after token expiry. A connection pool should request a valid token whenever it opens a new physical connection. See [AWS IAM authentication lifecycle](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAMDBAuth.Connecting.html).

Use a dedicated IAM-enabled SQL user with `CONNECT`, schema `USAGE`, and `SELECT` on approved tables for agents. AWS `rds-db:connect` authorization and SQL grants are separate. Reader routing may tolerate replica lag; choose the writer for reads requiring current data. A reader endpoint can route to the writer if no replicas exist, so SQL grants enforce read-only access. See [AWS reader endpoint behavior](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Endpoints.Reader.html).

Keep tokens in the client process rather than tool results, model context, logs, or committed files. Hosted agents need their own network path; a remote agent does not inherit a developer laptop's VPN connection. The MCP server exposes discovery and diagnostics, but no raw-token or arbitrary-SQL tool.

### DevOps fallback: one-command PostgreSQL login

```bash
aws-auth rds connect staging-db --username db_user --database appdb
```

With `--username`, the command opens a background SSM tunnel, waits up to 30 seconds for its local listener, generates an IAM token against the actual database endpoint and port, and starts interactive `psql`. `--database` defaults to `postgres`. Use `\q` to exit; the tunnel closes automatically on exit or failure. A 15-second PostgreSQL connection timeout bounds database connection attempts. An open local listener alone does not prove the bridge can reach the database.

Install the PostgreSQL client (`psql`) first; it is an optional external dependency, like the AWS CLI and Session Manager plugin. On Debian/Ubuntu use `sudo apt-get install postgresql-client`. This mode supports PostgreSQL and Aurora PostgreSQL with IAM authentication enabled, a SQL user granted `rds_iam` plus appropriate SQL privileges, and scoped `rds-db:connect` authorization. It never enables IAM authentication or modifies database users automatically. Without `--username`, `rds connect` retains its foreground tunnel behavior for GUI clients or other database engines.

TLS uses `verify-full`, the real endpoint for certificate verification, and `127.0.0.1` for the forwarded address. The AWS global RDS CA bundle is downloaded over verified HTTPS on first use, validated, and atomically cached at `~/.aws-auth/rds-global-bundle.pem`. Provide `--sslrootcert /path/to/bundle.pem` to use a different or updated bundle; delete the cached bundle to download it again. Token signing always uses the remote database port, even with `--local-port 15432`.

The token is never printed or included in subprocess arguments or environment variables. It is written atomically to a mode-0600 temporary PostgreSQL password file inside a private temporary directory, passed using `PGPASSFILE`, and removed when `psql` exits or fails. Inherited PostgreSQL environment settings are excluded, and personal `psql` startup scripts are skipped so they cannot override the connection setup. Forcefully killing the parent process can prevent temporary-file cleanup.

### Connect + token for an agent's database driver

When the agent's database client cannot reach the database over VPN or a VPC network, supply an SSM tunnel and a token without launching psql:

```bash
aws-auth --non-interactive rds connect staging-db --profile dev-readonly --reader \
  --username agent_reader --database appdb --local-port 15432 \
  --token-file ~/.aws-auth/staging-db.credentials.json
```

The command owns the tunnel and remains running. Launch it as a managed background process from the agent's runtime, or leave it running in a separate terminal. It waits for the local listener, generates a token against the real endpoint and remote database port, and atomically creates the requested JSON file. File availability signals local tunnel readiness, not successful database authentication or end-to-end network reachability. The external driver establishes and checks the actual database connection.

The file contains a `connection` object directly usable as psycopg connection keyword arguments: `host` (real endpoint), `hostaddr` (`127.0.0.1`), `port` (forwarded local port), `dbname`, `user`, `password` (IAM token), `sslmode` (`verify-full`), `sslrootcert`, and `connect_timeout`. Top-level `remote_port`, `issued_at`, and `expires_at` describe the signing port and token lifetime. `expires_at` is the 15-minute upper bound; underlying AWS credentials or server policy can shorten validity. No raw token is written to terminal output, arguments, or environment variables.

In the agent's driver process, after the file appears:

```python
import json
from pathlib import Path

import psycopg

path = Path.home() / ".aws-auth" / "staging-db.credentials.json"
settings = json.loads(path.read_text())["connection"]
with psycopg.connect(**settings) as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), current_user")
        rows = cursor.fetchall()
```

The token file is POSIX mode 0600 and newly created parent directories are 0700. Existing output files are never intentionally overwritten; use a distinct path for each session. A sibling mode-0600 `.lock` file serializes ownership and can remain after exit. Keep token files outside the repository, such as under `~/.aws-auth`, and out of model context and logs. The repository ignores and blocks `*.credentials.json` and their lock files as an additional safeguard; use this naming convention for handoffs. On Windows, directory ACLs must restrict access to the current user; POSIX permission modes are not an ACL guarantee.

On exit, Ctrl+C, or SIGTERM, the owner removes its token file and closes the local tunnel. Have agents send SIGTERM on POSIX (or Ctrl+C for a terminal-owned session) and wait for exit rather than abandoning the owner. Forceful process kills can prevent cleanup. The file is not automatically refreshed: existing database sessions can continue after token expiry, but new connections need a fresh token. Stop and rerun with the same path, or have the driver invoke `rds token` with the same endpoint selection and SQL user to refresh its in-memory password while retaining the tunnel.

This mode currently supports PostgreSQL/Aurora PostgreSQL, requires `--username`, and rejects the picker, SQL batch flags, and `--json`. It needs the AWS CLI, Session Manager plugin, bridge permissions, IAM database login, and database network reachability. It does not require psql or a PostgreSQL driver inside aws-auth; install the driver in the external client. The CA bundle is downloaded and cached as in the interactive mode. The existing tunnel-only command remains available for other engines.

### Database selection and DevOps scripts

An RDS cluster can contain multiple PostgreSQL databases. To choose one from a numbered table:

```bash
aws-auth rds connect staging-db --username db_user --select-database
```

The picker initially connects to `postgres` (or the name supplied with `--database`), then queries non-template databases that allow connections and for which the user has `CONNECT` privilege. The initial database must also allow that user to connect. It reuses the tunnel, generates a fresh IAM token after selection, and connects to the chosen database. Enter `q` to cancel and close the tunnel. The picker requires a terminal and rejects `--non-interactive`, `--command`, or `--file`; automated callers should specify `--database` directly. Database lists come from PostgreSQL, rather than the RDS API.

For DevOps scripts during on-call SSM access, optional psql batch helpers are available:

```bash
aws-auth --non-interactive rds connect staging-db --reader --username db_user --database appdb --command 'SELECT current_database(), current_user;' --csv
aws-auth --non-interactive rds connect staging-db --reader --username db_user --database appdb --file queries.sql --csv
```

Batch mode opens and closes its own tunnel, runs the supplied SQL or one psql meta-command, and returns the psql exit code. `--file -` reads SQL from stdin. `--command` and `--file` are mutually exclusive, and both require `--username`. SQL errors stop execution (`ON_ERROR_STOP=1`), the pager is disabled, and Python progress messages go to stderr while query results go to stdout. `--csv` selects CSV output for queries; it requires batch mode. CSV is not a JSON API and meta-commands may use other output formats. The existing MCP server exposes resource discovery and diagnostics; it does not expose arbitrary SQL execution or attach to a user's existing psql session.

CLI query mode executes the SQL supplied by the caller and does not inspect or restrict it; SQL files and psql meta-commands are executable input. Use database grants as the access boundary. Agent database clients use token-only or tunnel-plus-token-file mode instead of these psql helpers.

Choose `--reader` for queries that tolerate replica lag and `--writer` for changes or reads requiring the latest committed data. Omitting both keeps the existing writer/instance endpoint default. These flags are mutually exclusive. Aurora's reader endpoint can connect to the writer if there are no reader replicas, so endpoint selection is not a substitute for read-only SQL grants. Prefer stable cluster endpoints over individual instance IDs so Aurora can route connections after failover. Standalone RDS instances have no reader endpoint in this CLI; `--reader` fails when unavailable.

Useful psql commands (backslash commands do not need semicolons):

| Command | Purpose |
| --- | --- |
| `\l` | List databases |
| `\dn` | List schemas |
| `\dt` / `\dt schema_name.*` | List tables in the search path / a schema |
| `\d schema_name.table_name` | Describe a table |
| `\r` | Clear unfinished input (the `postgres->` prompt) |
| `\?` | Show psql command help |
| `\q` | Exit and close the tunnel |

SQL statements end with `;`, for example `SELECT current_database();`. To choose another database during a later connection, rerun the picker or pass `--database`; the temporary password file is scoped to the chosen database.

`rds list` displays a bordered, numbered table with identifier, kind, engine, status, full endpoint, port, and IAM authentication. An empty result shows a message for the selected region. Use `--json` for machine-readable discovery.

```bash
aws-auth rds list --profile staging-admin --region us-east-1 --json
aws-auth doctor --profile staging-admin --region us-east-1 --target i-0123456789abcdef0 --local-port 15432
aws-auth rds connect staging-db --profile staging-admin --region us-east-1 --via i-0123456789abcdef0 --local-port 15432
```

### Remember or discover a bridge

For an existing bridge, save it once:

```bash
aws-auth rds connect staging-db --profile staging-admin --via i-0123456789abcdef0 --remember-via
aws-auth rds connect staging-db --profile staging-admin
```

The local port defaults to the database port. Use `--local-port 15432` when that port is occupied or when running multiple tunnels. Explicit `--via` always overrides the saved choice; it updates the saved choice only with `--remember-via`.

Without a saved choice, discovery considers all running EC2 instances in the selected account and region. Only online SSM nodes with agent version 3.1.1374.0 or later qualify. The CLI randomly selects a qualifying instance and saves it automatically, without tags or interactive prompts. Use `--choose-via` to discover and pick again. If a saved bridge is unavailable, the CLI automatically discovers a replacement. To use a specific host, pass `--via INSTANCE_ID`.

Selections are stored atomically with mode 0600 in `~/.aws-auth/rds_bridges.json`, scoped by verified AWS account, region, database kind, and database identifier. Writer and reader connections share the choice. Profiles accessing the same account share this preference; IAM still controls whether each role can open the session.

Discovery additionally requires `ec2:DescribeInstances`, `ssm:DescribeInstanceInformation`, and `sts:GetCallerIdentity`; remembering an explicit bridge needs the latter two. Plain explicit `--via` retains the original permissions without discovery or preference writes. Restrict IAM session permissions and bridge network access separately. Discovery does not prove database DNS or network reachability, and candidates may be in different VPCs. If the selected instance cannot reach the database, use `--via` to specify a reachable instance.

Developers already connected through Client VPN can connect their database client directly to the private endpoint shown by `rds list`; no SSM bridge is needed for that path.

The connection path is local client → local forwarded port → SSM-managed instance → private database endpoint. The tunnel runs in the foreground; Ctrl+C stops the local process group. No inbound SSH rule or SSH key is needed. SSM uses the `AWS-StartPortForwardingSessionToRemoteHost` document. The host resolves from the bridge, not the laptop.

Use `--reader` for an Aurora reader endpoint. Cluster members are omitted from the standalone-instance list to avoid duplicate entries. If a cluster and standalone instance share an identifier, specify `--kind cluster` or `--kind instance`. Provisioning databases without endpoints produce an error when selected.

Pass `--profile`, `--region`, and `--json` after the operation as shown. Omitted profiles use the current terminal profile or saved active profile. Omitted regions use `AWS_REGION`, `AWS_DEFAULT_REGION`, the selected profile, then `us-east-1`. `rds connect` does not support JSON output because AWS CLI and the plugin own the foreground session.

An existing `AWS_PROFILE` overrides the most recent saved login. Direct invocations such as `python aws-auth.py` cannot update the parent shell. To use the most recent login, explicitly pass its name with `--profile`, or run `export AWS_PROFILE="$(cat ~/.aws-auth/current_profile)"` in Bash/Zsh. PowerShell users can run `$env:AWS_PROFILE = (Get-Content "$HOME\.aws-auth\current_profile" -Raw).Trim()`. Then invoke `python aws-auth.py rds list` (the `rds` operation is an argument to the CLI entry point).

`doctor` checks local dependencies, STS identity, local port availability when requested, and SSM registration/status/agent version when a target is supplied. It returns exit code 1 for failed checks. It does **not** prove database reachability or database authentication; test these with a database client through the tunnel. A port check is advisory because another process can bind it before the tunnel starts.

## Database TLS and authentication

Keep certificate and hostname verification enabled. The database certificate identifies its real endpoint, not `localhost`.

For PostgreSQL clients using libpq, supply the database endpoint as `host` and loopback as `hostaddr`. With a tunnel on port 15432:

```bash
psql "host=writer.example.com hostaddr=127.0.0.1 port=15432 dbname=appdb user=db_user sslmode=verify-full sslrootcert=/path/to/rds-ca-bundle.pem"
```

Replace the example hostname with the endpoint returned by discovery and use the appropriate AWS RDS CA bundle. Enter the database password when prompted. GUI clients need an equivalent separation between the certificate hostname and tunnel address; consult their TLS settings. If they cannot separate these values, use an explicit local hostname mapping or a client-supported tunnel integration that preserves the actual hostname. Do not disable verification to accommodate the tunnel.

For IAM-enabled databases, explicitly generate an authentication token:

```bash
aws-auth rds token staging-db --profile staging-admin --region us-east-1 --username db_user
```

The token is signed against the selected real endpoint and its database port, not the forwarded local address/port. `--reader` selects the reader endpoint for both discovery and signing. Tokens last 15 minutes for establishing a connection; expiry does not close an established database session. Use the token as the client password with TLS enabled. Token output is sensitive: avoid shell tracing, logs, and shared transcripts. No token-generation tool is exposed through MCP.

## Permissions

Discovery requires `rds:DescribeDBClusters` and `rds:DescribeDBInstances`. Optional diagnostics use `ssm:DescribeInstanceInformation`. Opening a tunnel requires `ssm:StartSession` authorization for the chosen instance and the AWS port-forwarding document; session cleanup policies should permit `ssm:TerminateSession` for the user's sessions. The managed instance needs its own Systems Manager role, commonly `AmazonSSMManagedInstanceCore` or an equivalent scoped policy.

IAM database login additionally requires `rds-db:connect` for the actual database resource ID and SQL username, IAM authentication enabled on the database, and a properly configured SQL user. Token generation is local signing and does not prove those permissions or user configuration are correct. Password authentication does not require `rds-db:connect`.

## Architecture and verification

- `rds_manager.py` owns paginated discovery, endpoint selection, and token signing.
- `connection_handoff.py` owns private token-file publication and cleanup for external clients using an SSM tunnel.
- `tunnel_manager.py` validates targets/ports and runs the foreground SSM subprocess with explicit profile and region.
- `diagnostics.py` reports prerequisites without changing AWS resources.
- `resource_cli.py` dispatches noninteractive resource operations.
- `credential_service.py` renews named role credentials within a 300-second expiry margin.

For isolated subprocess execution without copying keys into the parent shell:

```bash
aws-auth exec --profile dev-readonly -- aws sts get-caller-identity
```

This removes inherited AWS access keys and session tokens from the child environment and sets its named profile. The command's exit status is propagated. Install updated shell wrappers to prevent resource commands from changing the terminal's selected profile.

Run `make check` and `make build` to validate changes. The build target creates the standalone executable without installing it; `make install` performs the installer workflow.

## AWS references

- [Session Manager remote-host port forwarding](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-sessions-start.html#sessions-remote-port-forwarding)
- [Aurora IAM database authentication](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/UsingWithRDS.IAMDBAuth.html)
- [Connecting with IAM authentication](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/UsingWithRDS.IAMDBAuth.Connecting.html)
