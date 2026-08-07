import pytest

import ga4_server


def test_missing_service_account_fails_with_actionable_message(monkeypatch):
    """Authentication must fail locally without making a Google API call."""
    monkeypatch.setattr(ga4_server, "POSSIBLE_CREDENTIAL_PATHS", [])
    monkeypatch.setattr(ga4_server, "_cached_credentials", None)

    with pytest.raises(FileNotFoundError, match="GA4 authentication failed"):
        ga4_server._get_credentials()
