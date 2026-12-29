"""Public boundary checks for unauthenticated browser requests and redirects."""

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import BloodBrowserSwarmAdapter
from fractalpus.ghost_hands.tier_policy import (
    AuthCredentialRejectedError,
    validate_headless_browse_url,
    validate_unauthenticated_headers,
)


@pytest.mark.parametrize(
    "name",
    [
        "X-Access-Token",
        "Private-Token",
        "authorization",
        "Cookie",
        "Host",
        "X-Unrecognized",
        " Accept",
    ],
)
def test_only_explicit_unauthenticated_headers_are_accepted(name: str) -> None:
    with pytest.raises(AuthCredentialRejectedError):
        validate_unauthenticated_headers({name: "opaque"})


@pytest.mark.parametrize("value", ["Bearer opaque", "Basic opaque", "en\r\nCookie: sid"])
def test_allowlisted_header_cannot_smuggle_credentials(value: str) -> None:
    with pytest.raises(AuthCredentialRejectedError):
        validate_unauthenticated_headers({"User-Agent": value})


@pytest.mark.parametrize(
    "suffix",
    [
        "?access_token=opaque",
        "?api_key=opaque",
        "?token=opaque",
        "?q=docs&Private-Token=opaque",
        "?q=docs&%61ccess%255ftoken=opaque",
        "?q=docs;X-Api-Key=opaque",
        "?SESSION_ID=opaque",
        "?client_secret=opaque",
        "?X-Amz-Signature=opaque",
        "?password=opaque",
        "?auth=",
        "#/login?access_token=opaque",
    ],
)
def test_credential_parameters_stop_both_initial_and_redirect_requests(suffix: str) -> None:
    lookups = []

    def resolve(host: str) -> list[str]:
        lookups.append(host)
        return ["93.184.216.34"]

    url = "https://example.org/docs" + suffix
    adapter = BloodBrowserSwarmAdapter(dns_resolver=resolve)
    try:
        with pytest.raises(AuthCredentialRejectedError) as denied:
            adapter.fetch(url, raise_on_auth_error=True)
        assert "opaque" not in str(denied.value)
        with pytest.raises(AuthCredentialRejectedError):
            validate_headless_browse_url(url, previous_scheme="https", dns_resolver=resolve)
        assert lookups == []
    finally:
        adapter.close()


def test_public_search_with_negotiation_headers_is_allowed() -> None:
    headers = {
        "Accept": "text/html",
        "accept-LANGUAGE": "en-US",
        "Accept-Encoding": "identity",
        "User-Agent": "DocsReader/1.0",
    }
    assert validate_unauthenticated_headers(
        headers, url="https://example.org/docs?q=access_token&page=2#token"
    ) == headers
