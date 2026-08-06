# Contributing to GA4 MCP Server

Thank you for contributing. Please open or reference an issue, create a focused branch, and submit a pull request using conventional commits (`feat:`, `fix:`, `chore:`, or `docs:`).

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e . ruff build
ruff check .
python -m build
```

Never commit Google service-account files, OAuth tokens, `.env` files, or other credentials. See [SECURITY.md](SECURITY.md) for vulnerability reporting.
