"""A small client for running DAX queries against a deployed Power BI semantic
model through the Power BI "Execute Queries" REST API.

WHY THE EXECUTE QUERIES API?
----------------------------
It's plain HTTPS + JSON, so it runs on any GitHub runner with no drivers
(unlike the XMLA endpoint, which needs ADOMD client libraries). It works on
Pro, PPU and Premium/Fabric capacity. Limits to know about:
  - one query per request (so each test file must contain ONE EVALUATE)
  - 100,000 rows / 1,000,000 values per result (plenty for test results)
  - rate limited per identity (handled below with retries)

AUTHENTICATION
--------------
Uses the same service principal and the same azure-identity library as
deploy.py, so there is one identity and one auth library for the whole
pipeline. Credentials come from environment variables, never from code.
"""

from __future__ import annotations

import logging
import os
import time

import requests
from azure.identity import ClientSecretCredential

# The OAuth "scope" for the Power BI REST API. ".default" means "whatever
# permissions this service principal has been granted".
POWERBI_SCOPE = "https://analysis.windows.net/powerbi/api/.default"
API_ROOT = "https://api.powerbi.com/v1.0/myorg"

REQUIRED_ENV_VARS = ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET")

# Messages from this module go through the logging setup of whichever script uses it
log = logging.getLogger(__name__)


class ConfigError(Exception):
    """A setup problem (e.g. missing credentials). Scripts exit with code 2 on this,
    so a broken setup is easy to tell apart from failing tests (code 1)."""


class QueryError(Exception):
    """A query that could not be run: HTTP error, DAX error, or malformed response."""


def credential_from_env() -> ClientSecretCredential:
    """Build a service principal credential from environment variables.

    Raises ConfigError listing every missing variable at once, so whoever is
    setting things up fixes them all in one go instead of one per run.
    """
    missing = [v for v in REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        raise ConfigError(f"Missing environment variables: {', '.join(missing)}")

    return ClientSecretCredential(
        tenant_id=os.environ["AZURE_TENANT_ID"],
        client_id=os.environ["AZURE_CLIENT_ID"],
        client_secret=os.environ["AZURE_CLIENT_SECRET"],
    )


def no_match_message(name: str, datasets: dict[str, str]) -> str:
    """Explain a failed name lookup, with the closest candidates, so a typo or a
    renamed model is quick to spot."""
    lower = {n.lower(): n for n in datasets}
    if name.lower() in lower:
        return f"No semantic model named '{name}'. Did you mean '{lower[name.lower()]}'? (names are case-sensitive)"
    available = ", ".join(sorted(datasets)[:20]) or "(none)"
    return f"No semantic model named '{name}' in the workspace. Models found: {available}"


def normalise_row(raw_row: dict) -> dict:
    """Turn API column keys into plain names.

    The API returns keys such as "Site[SiteName]" for columns and "[SPEFR]"
    for measures and named expressions. Keeping only the part inside the last
    brackets ("SiteName", "SPEFR") means calling code doesn't depend on how
    the API formats keys.
    """
    return {key.split("[")[-1].rstrip("]"): value for key, value in raw_row.items()}


class PowerBIClient:
    """Runs DAX queries against semantic models.

    One client is created per script run and reused for every query, so the
    HTTP connection is reused too (via requests.Session).
    """

    def __init__(
        self,
        credential=None,
        max_retries: int = 3,
        timeout_seconds: int = 300,
    ):
        # The credential can be passed in (e.g. a different auth method, or a
        # fake one in unit tests). By default it's built from environment variables.
        self._credential = credential or credential_from_env()
        self._session = requests.Session()
        self._max_retries = max_retries
        self._timeout = timeout_seconds  # Large test files can be slow on a cold model

    def _auth_header(self) -> dict:
        # A token is requested for every call. azure-identity caches it and only
        # fetches a new one when it's about to expire, so this is cheap. It also
        # means long runs never fail halfway because a token expired after an hour.
        token = self._credential.get_token(POWERBI_SCOPE).token
        return {"Authorization": f"Bearer {token}"}

    def execute_query(self, workspace_id: str, dataset_id: str, query: str) -> list[dict]:
        """Run one DAX query and return its rows, with keys normalised by normalise_row().

        Raises QueryError with a readable message if the query can't be run.
        """
        url = f"{API_ROOT}/groups/{workspace_id}/datasets/{dataset_id}/executeQueries"
        body = {
            "queries": [{"query": query}],
            # includeNulls: a blank value comes back as None instead of the key
            # being left out, so a blank is never mistaken for a missing column
            "serializerSettings": {"includeNulls": True},
        }

        for attempt in range(1, self._max_retries + 1):
            try:
                resp = self._session.post(url, headers=self._auth_header(), json=body, timeout=self._timeout)
            except requests.RequestException as exc:
                # Network-level failure (DNS, connection reset, timeout)
                raise QueryError(f"Request failed: {exc}") from exc

            # 429 = throttled, 5xx = transient service problem. Both are worth
            # retrying, so a growing test suite doesn't fail the pipeline at random
            retryable = resp.status_code == 429 or resp.status_code >= 500
            if retryable and attempt < self._max_retries:
                # Respect the API's Retry-After header if it sends one;
                # otherwise back off exponentially (10s, 20s, ...)
                wait = int(resp.headers.get("Retry-After", 5 * 2 ** attempt))
                log.warning("HTTP %s, retrying in %ss (attempt %s/%s)", resp.status_code, wait, attempt, self._max_retries)
                time.sleep(wait)
                continue
            break

        if not resp.ok:
            # Keep the response body: it's where the API explains permission and
            # tenant-setting problems. Truncated so a huge body can't flood the log
            raise QueryError(f"HTTP {resp.status_code}: {resp.text[:1000]}")

        try:
            result = resp.json()["results"][0]
        except (ValueError, KeyError, IndexError) as exc:
            raise QueryError(f"Unexpected response format: {resp.text[:500]}") from exc

        # DAX errors (unknown column, syntax error) come back as HTTP 200 with
        # an "error" object, so they need checking separately from HTTP errors
        if "error" in result:
            raise QueryError(f"DAX error: {result['error']}")

        return [normalise_row(row) for row in result["tables"][0]["rows"]]

    def list_datasets(self, workspace_id: str) -> dict[str, str]:
        """Return {semantic model name: dataset ID} for every model in a workspace.

        Lets scripts find models by NAME, so dataset IDs don't need to be stored
        in secrets or config: an ID can't be copied into the wrong place, and a
        model that's deleted and recreated (new ID, same name) still works.
        """
        url = f"{API_ROOT}/groups/{workspace_id}/datasets"
        try:
            resp = self._session.get(url, headers=self._auth_header(), timeout=60)
        except requests.RequestException as exc:
            raise QueryError(f"Could not list semantic models: {exc}") from exc
        if not resp.ok:
            raise QueryError(f"Could not list semantic models: HTTP {resp.status_code}: {resp.text[:500]}")

        datasets: dict[str, str] = {}
        for ds in resp.json().get("value", []):
            name, ds_id = ds.get("name"), ds.get("id")
            if name in datasets:
                # Two models with the same name: matching by name would be a
                # guess, so stop and say so rather than test the wrong one
                raise QueryError(f"Workspace has more than one semantic model named '{name}'")
            datasets[name] = ds_id
        return datasets

    def resolve_dataset_id(self, workspace_id: str, name: str) -> str:
        """Find one model's dataset ID by name. Raises QueryError if there's no exact match."""
        datasets = self.list_datasets(workspace_id)
        if name in datasets:
            return datasets[name]
        raise QueryError(no_match_message(name, datasets))

    def refresh_dataset(
        self,
        workspace_id: str,
        dataset_id: str,
        timeout_seconds: int = 3600,
        poll_seconds: int = 30,
    ) -> None:
        """Start a refresh and wait for it to finish.

        Tests must run against freshly loaded data, and the refresh API is
        asynchronous (it returns as soon as the refresh is QUEUED), so this
        polls the refresh history until the newest refresh completes.
        Raises QueryError if the refresh fails or takes longer than timeout_seconds.
        """
        base = f"{API_ROOT}/groups/{workspace_id}/datasets/{dataset_id}/refreshes"

        # notifyOption must be NoNotification for a service principal: it has
        # no mailbox, and the API rejects other values for app-only calls
        resp = self._session.post(base, headers=self._auth_header(),
                                  json={"notifyOption": "NoNotification"}, timeout=60)
        if resp.status_code != 202:   # 202 Accepted = refresh queued
            raise QueryError(f"Could not start refresh: HTTP {resp.status_code}: {resp.text[:1000]}")

        # The refresh request ID lets us find THIS refresh in the history, rather
        # than mistaking an earlier or scheduled refresh for ours
        request_id = resp.headers.get("RequestId")
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            time.sleep(poll_seconds)
            hist = self._session.get(f"{base}?$top=5", headers=self._auth_header(), timeout=60)
            if not hist.ok:
                raise QueryError(f"Could not read refresh status: HTTP {hist.status_code}: {hist.text[:500]}")

            refreshes = hist.json().get("value", [])
            ours = next((r for r in refreshes if r.get("requestId") == request_id), None)
            if ours is None and refreshes:
                ours = refreshes[0]   # Fallback if the API didn't return a request ID: newest refresh

            status = (ours or {}).get("status", "Unknown")
            # "Unknown" is the API's status for an in-progress refresh
            if status == "Completed":
                log.info("Refresh completed.")
                return
            if status in ("Failed", "Disabled", "Cancelled"):
                detail = ours.get("serviceExceptionJson", "")
                raise QueryError(f"Refresh {status.lower()}: {detail}")
            log.info("Refresh in progress (status: %s) ...", status)

        raise QueryError(f"Refresh did not finish within {timeout_seconds}s")
