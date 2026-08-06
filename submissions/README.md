# MCP Directory Submissions

Submit this server to MCP directories only after its first public PyPI release. The release workflow uses GitHub Actions OIDC trusted publishing and does not store a PyPI API token.

## Candidate directories

| Directory | Status | Notes |
| --- | --- | --- |
| Official MCP Registry | Pending | Submit the released PyPI package and stdio configuration. |
| awesome-mcp-servers | Pending | Submit after package and documentation are live. |

## Installation configuration

```json
{
  "command": "uvx",
  "args": ["--from", "luminarylane-ga4-mcp", "luminarylane-ga4-mcp"],
  "env": {
    "GA4_CREDENTIALS_PATH": "/absolute/path/to/service-account.json"
  }
}
```
