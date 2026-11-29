# Model Context Protocol (MCP) Integration Guide

`aws-auth` comes with a built-in **Model Context Protocol (MCP)** server, enabling AI pair-programmers and LLM agents (such as Claude Desktop, Cursor, Antigravity, and Gemini) to securely inspect AWS infrastructure and switch profiles on your behalf.

---

## 🛠️ Setting Up MCP

### 1. Claude Desktop

Add the following to your `claude_desktop_config.json`:
- **macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows**: `%APPDATA%\Claude\claude_desktop_config.json`
- **Linux**: `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "aws-auth": {
      "command": "aws-auth",
      "args": ["--mcp"]
    }
  }
}
```

If installed in a virtual environment:
```json
{
  "mcpServers": {
    "aws-auth": {
      "command": "/path/to/venv/bin/python",
      "args": ["-m", "aws_auth.mcp_server"]
    }
  }
}
```

---

### 2. Cursor / Antigravity IDE

Add to your MCP settings or workspace configuration:

```json
{
  "mcpServers": {
    "aws-auth": {
      "command": "aws-auth-mcp"
    }
  }
}
```

---

## 🧰 Available MCP Tools

| Tool Name | Parameters | Purpose |
| :--- | :--- | :--- |
| `aws_list_profiles` | None | Lists all configured AWS profiles in `~/.aws/credentials` and indicates the default. |
| `aws_switch_profile` | `profile_name` (string) | Selects a named profile for this MCP server; leaves default credentials and terminal profiles untouched. |
| `aws_get_caller_identity` | `profile_name` (optional) | Returns active AWS Account ID, IAM User/Role ARN, and UserId. |
| `aws_ensure_credentials` | `profile_name` (optional) | Renews the exact AWS role using cached SSO authentication and verifies it with STS. Returns an error requiring terminal login if renewal is unavailable; never prompts. |
| `aws_get_session_env` | `profile_name`, `include_credentials` (optional) | Returns profile/region environment by default. Raw credentials require explicit `include_credentials=true`. |
| `aws_list_ec2_instances` | `profile_name`, `region` | Lists EC2 instances (ID, State, Public/Private IPs, Name tags). |
| `aws_list_eks_clusters` | `profile_name`, `region` | Lists available Amazon EKS cluster names in the active region. |
| `aws_update_kubeconfig` | `cluster_name`, `region`, `profile_name` | Automatically executes `aws eks update-kubeconfig` to configure local `~/.kube/config`. |
| `aws_list_rds_databases` | `profile_name`, `region` (optional) | Lists Aurora cluster and standalone RDS endpoints without fetching passwords or tokens. |
| `aws_connection_diagnostics` | `profile_name`, `region`, `target`, `local_port` (optional) | Checks identity, dependencies, local port availability, and SSM target prerequisites. |

Omitted profiles use the MCP server's selected profile, then normal active-profile resolution. Explicit profile arguments take precedence. Regions use the environment/profile defaults when omitted. Use the CLI's foreground `rds connect` command to keep a tunnel open; MCP discovery and diagnostics do not start tunnels or run SQL.

---

## 🔒 Security Guarantee

- **Credential Output Is Opt-In**: Discovery and diagnostics do not return credentials. `aws_get_session_env` can expose profile credentials only when explicitly requested with `include_credentials=true`; treat that response as sensitive.
- **Strict File Permissions**: All cached tokens and credentials written to disk are enforced with POSIX `0600` permissions.
- **Short-Lived STS Sessions**: Credentials automatically expire based on IAM session policies.
